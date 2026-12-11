"""One title, one selected translator. No fallback, credential discovery or retries."""
import asyncio
from email.utils import parsedate_to_datetime
import html
import json
import os
import re
import time

import aiohttp


PROVIDERS = ('google_v1', 'mymemory', 'deepl', 'google_cloud', 'azure', 'local')
KEY_FIELDS = {'deepl': 'deepl_api_key', 'google_cloud': 'google_translate_api_key', 'azure': 'azure_translate_key'}
_GOOGLE_V1 = 'https://translate.googleapis.com/translate_a/single'
_MYMEMORY = 'https://api.mymemory.translated.net/get'
_DEEPL = 'https://api.deepl.com/v2/translate'
_DEEPL_FREE = 'https://api-free.deepl.com/v2/translate'
_GOOGLE_CLOUD = 'https://translation.googleapis.com/language/translate/v2'
_AZURE = 'https://api.cognitive.microsofttranslator.com/translate'
_MAX_RESPONSE = 65536
_COOLDOWNS = {}  # monotonic deadlines; at most one per allowlisted provider


def valid_key(value):
    return isinstance(value, str) and bool(re.fullmatch(r'[!-~]{1,512}', value))


def valid_region(value):
    return isinstance(value, str) and (value == '' or bool(re.fullmatch(r'[a-z0-9-]{1,63}', value)))


def configured(provider, key=''):
    if provider == 'local':
        return bool(os.environ.get('JAVMASTER_TRANSLATE_URL', '').strip())
    return valid_key(key) if provider in KEY_FIELDS else provider in ('google_v1', 'mymemory')


def _request(provider, source, target, title, key, region):
    zh = target == 'zh'
    target_cn = 'zh-CN' if zh else target
    if provider == 'google_v1':
        return 'GET', _GOOGLE_V1, {'params': {'client': 'gtx', 'sl': source, 'tl': target_cn, 'dt': 't', 'q': title}}
    if provider == 'mymemory':
        return 'GET', _MYMEMORY, {'params': {'q': title, 'langpair': f'{source}|{target_cn}'}}
    if provider == 'deepl':
        return 'POST', _DEEPL_FREE if key.endswith(':fx') else _DEEPL, {
            'headers': {'Authorization': 'DeepL-Auth-Key ' + key},
            'json': {'text': [title], 'source_lang': source.upper(), 'target_lang': 'ZH-HANS' if zh else 'EN-US'}}
    if provider == 'google_cloud':
        return 'POST', _GOOGLE_CLOUD, {'headers': {'x-goog-api-key': key},
                                       'json': {'q': [title], 'source': source, 'target': target_cn, 'format': 'text'}}
    if provider == 'azure':
        headers = {'Ocp-Apim-Subscription-Key': key}
        if region:
            headers['Ocp-Apim-Subscription-Region'] = region
        return 'POST', _AZURE, {'headers': headers, 'json': [{'Text': title}],
                                'params': {'api-version': '3.0', 'from': source, 'to': 'zh-Hans' if zh else target}}
    if provider == 'local':
        return 'POST', os.environ.get('JAVMASTER_TRANSLATE_URL', '').strip(), {
            'json': {'q': title, 'source': source, 'target': target, 'format': 'text'}}
    raise ValueError('Unsupported title translation provider')


def _text(provider, data):
    if provider == 'google_v1':
        segments = data[0]
        if not isinstance(segments, list) or not segments or not all(
                isinstance(s, list) and s and isinstance(s[0], str) and s[0].strip() for s in segments):
            return None
        return ''.join(s[0] for s in segments)
    if provider == 'mymemory':
        if str(data['responseStatus']) != '200':
            return None
        text = data['responseData']['translatedText']
    elif provider == 'google_cloud':
        text = data['data']['translations'][0]['translatedText']
    elif provider == 'deepl':
        return data['translations'][0]['text']
    elif provider == 'azure':
        return data[0]['translations'][0]['text']
    else:
        return data['translatedText']
    return html.unescape(text) if isinstance(text, str) else None


def _cooldown(provider, retry_after):
    delay = 60
    if retry_after:
        try:
            delay = max(delay, int(retry_after))
        except ValueError:
            try:
                delay = max(delay, parsedate_to_datetime(retry_after).timestamp() - time.time())
            except (TypeError, ValueError, OverflowError, OSError):
                pass
    # Never retry early even if the server requests more than a day.
    deadline = time.monotonic() + min(delay, 10**20)
    _COOLDOWNS[provider] = max(deadline, _COOLDOWNS.get(provider, 0))


async def fetch(provider, source, target, title, key, region, timeout):
    """Return (candidate text, safe reason). Never propagate URL/header/body in an error."""
    if _COOLDOWNS.get(provider, 0) > time.monotonic():
        return None, 'rate_limited'
    try:
        if len(title.encode('utf-8')) > (500 if provider == 'mymemory' else 4096):
            return None, 'title_too_long'
        method, url, kwargs = _request(provider, source, target, title, key, region)
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout), trust_env=False,
                                         auto_decompress=False, headers={'Accept-Encoding': 'identity'},
                                         cookie_jar=aiohttp.DummyCookieJar()) as session:
            async with session.request(method, url, allow_redirects=False, **kwargs) as response:
                if response.status == 429:
                    _cooldown(provider, response.headers.get('Retry-After'))
                    return None, 'rate_limited'
                if response.status != 200:
                    return None, f'http_{response.status}'
                if response.headers.get('Content-Encoding', 'identity').lower() != 'identity':
                    return None, 'invalid_response'
                body = bytearray()
                async for chunk in response.content.iter_chunked(8192):
                    if len(body) + len(chunk) > _MAX_RESPONSE:
                        return None, 'invalid_response'
                    body.extend(chunk)
                data = json.loads(body)
                if provider == 'mymemory' and isinstance(data, dict) and (
                        data.get('quotaFinished') is True or str(data.get('responseStatus')) == '429'):
                    _cooldown(provider, response.headers.get('Retry-After'))
                    return None, 'rate_limited'
                text = _text(provider, data)
                if not isinstance(text, str) or not text.strip() or (key and key in text):
                    return None, 'invalid_response'
                return text.strip(), None
    except asyncio.TimeoutError:
        return None, 'timeout'
    except aiohttp.InvalidURL:
        return None, 'invalid_endpoint'
    except (TypeError, KeyError, IndexError, ValueError, RecursionError):
        return None, 'invalid_response'
    except (aiohttp.ClientError, OSError):
        return None, 'service_unavailable'

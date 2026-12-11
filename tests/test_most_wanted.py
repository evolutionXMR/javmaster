import asyncio
import unittest
from unittest.mock import AsyncMock, patch
import most_wanted as mw


def card(i, link=None):
    return f'<div id="vid_v{i}" class="video"><a title="metadata" href="{link or f"./v{i}.html"}"><div class="id">T-{i}</div><img src="//pics.dmm.co.jp/mono/example.jpg"><div class="title">Title &amp; {i}</div></a><div class="toolbar"></div></div>'


class MostWanted(unittest.IsolatedAsyncioTestCase):
    def test_parser(self):
        p = mw.Cards(); p.feed(card(8, 'https://other.invalid/') + card(7) + card(7) + ''.join(card(i) for i in range(40))); p.close()
        self.assertEqual([r['code'] for r in p.rows], ['T-7'] + [f'T-{i}' for i in range(20) if i != 7]); self.assertEqual(p.rows[0]['title'], 'Title & 7'); self.assertEqual(p.rows[0]['url'], 'https://www.javlibrary.com/cn/v7.html')

    def test_source_gate(self):
        import config
        for s, expected in [('javdb,javlibrary', False), (' JAVLIBRARY , javdb', True), ('', False)]:
            with patch.object(config, 'METADATA_SOURCE_ORDER', s): self.assertEqual(mw.enabled(), expected)

    async def test_disabled_does_not_fetch(self):
        with patch.object(mw, 'enabled', return_value=False), patch.object(mw, 'fetch_rows', new_callable=AsyncMock) as f:
            with self.assertRaises(PermissionError): await mw.chart()
            f.assert_not_awaited()

    async def test_chart_sources_and_state_are_separate(self):
        import app_core
        saved={}
        async def get(path, default): return saved.get(path, default)
        async def save(path, value): saved[path]=value
        async def fetch(kind): return [{'code':kind}]
        with patch.object(mw,'enabled',return_value=True), patch.object(mw,'_retry_after',{}), patch.object(app_core,'load_json',get), patch.object(app_core,'save_json',save), patch.object(mw,'fetch_rows',side_effect=fetch) as f:
            for k in (*mw.URLS, *mw.URLS): self.assertEqual((await mw.chart(kind=k))['items'][0]['code'],k)
            self.assertEqual(len(saved),2); self.assertEqual(f.await_count,2)
            self.assertTrue(mw.URLS['best-rated'].endswith('vl_bestrated.php'))

    async def test_cache(self):
        import app_core
        storage={}
        async def get(*_): return dict(storage)
        async def save(path, value): storage.update(value)
        with patch.object(mw,'enabled',return_value=True), patch.object(mw,'_retry_after',{}), patch.object(mw,'_locks',{'most-wanted':asyncio.Lock()}), patch.object(app_core,'load_json',get), patch.object(app_core,'save_json',save), patch.object(mw,'fetch_rows',new_callable=AsyncMock) as fetch:
            fetch.return_value=[{'code':'test'}]; a,b=await asyncio.gather(mw.chart(),mw.chart()); self.assertEqual(a,b); fetch.assert_awaited_once(); storage['updated']-=4000; fetch.side_effect=RuntimeError(); self.assertTrue((await mw.chart())['stale']); self.assertEqual((await mw.chart())['items'],a['items']); self.assertEqual(fetch.await_count,2)

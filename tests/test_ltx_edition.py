import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from xml.etree import ElementTree as ET

import app_core as ac
import jav_scraper as js


class Editions(unittest.IsolatedAsyncioTestCase):
    def test_names(self):
        for name,local,sub in [('4k688.com@ADN-796-LTX.mp4','ADN-796-LTX',False),('ADN-796_ltx.mkv','ADN-796-LTX',False),('ADN-796-LTX-C.mp4','ADN-796-LTX-C',True),('ADN-796ch-LTX.mp4','ADN-796-LTX-C',True),('ADN-796-LTX2.mp4','ADN-796',False),('LTX@ADN-796.mp4','ADN-796',False),('ADN-796-C.mp4','ADN-796-C',True)]:
            with self.subTest(name=name):
                self.assertEqual(js.extract_movie_code_info(name),dict(code='ADN-796',local_code=local,has_chinese_subtitle=sub))

    def test_other_edition_identity_and_actor_alias(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); folder=root/'Actor'/'ADN-796'; folder.mkdir(parents=True)
            (folder/'ADN-796-LTX.mkv').touch(); nfo=folder/'ADN-796-LTX.nfo'
            nfo.write_text('<movie><num>ADN-796</num></movie>')
            js._check_edition_peers(folder,'ADN-796','ADN-796')
            self.assertEqual(js._edition_folder(root,root/'Alias'/'ADN-796','ADN-796','ADN-796'),folder)
            nfo.write_text('<movie><num>OTHER-123</num></movie>')
            with self.assertRaises(FileExistsError): js._check_edition_peers(folder,'ADN-796','ADN-796')

    def test_part_groups_do_not_mix(self):
        def video(name):return {'path':name}
        group=ac._part_groups([video('ADN-796-LTX-CD1.mp4'),video('ADN-796-LTX-CD2.mp4')]);self.assertEqual(group[0]['base'],'ADN-796-LTX')
        self.assertFalse(ac._part_groups([video('ADN-796-CD1.mp4'),video('ADN-796-LTX-CD2.mp4')]))

    async def test_versions_coexist_and_duplicate_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);out=root/'library';task=root/'ADN-796-LTX';task.mkdir();dest=out/'Actor'/'ADN-796';dest.mkdir(parents=True)
            originals={'ADN-796.mp4':b'original','ADN-796.nfo':b'<movie><num>ADN-796</num><title>custom</title></movie>','poster.jpg':b'art','thumb.jpg':b'art'}
            for name,content in originals.items():(dest/name).write_bytes(content)
            source=task/'ADN-796.mp4';source.write_bytes(b'edition bytes');sub=task/'ADN-796.srt';sub.write_bytes(b'subtitle')
            meta=dict(code='ADN-796',source='javlibrary',title='Example',page_code='ADN-796',actors=['Actor'],genres=[],url='https://example.test/movie')
            with patch.object(js,'fetch_metadata',new=AsyncMock(return_value=meta)) as lookup:
                result=await js.scrape_movie(source,out,members=[str(source),str(sub)]); lookup.assert_awaited_once_with('ADN-796')
                self.assertEqual(Path(result['video_path']),dest/'ADN-796-LTX.mp4');self.assertEqual((dest/'ADN-796-LTX.srt').read_bytes(),b'subtitle');self.assertEqual(Path(result['nfo_path']),dest/'ADN-796-LTX.nfo');self.assertEqual(len(list(dest.glob('*.nfo'))),2);self.assertEqual(ET.parse(result['nfo_path']).findtext('num'),'ADN-796');self.assertEqual((dest/'ADN-796-LTX.mp4').read_bytes(),b'edition bytes')
                source.write_bytes(b'second LTX');
                with self.assertRaises(FileExistsError):await js.scrape_movie(source,out,members=[str(source)])
                self.assertEqual(source.read_bytes(),b'second LTX');self.assertEqual((dest/'ADN-796-LTX.mp4').read_bytes(),b'edition bytes')
                for name,content in originals.items():self.assertEqual((dest/name).read_bytes(),content)

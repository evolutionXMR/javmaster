import unittest
import app_core as core


class ClassificationTests(unittest.TestCase):
    def test_confirmed_jav_prefixes_are_not_unknown(self):
        # Confirmed against JavMaster's own task and actress-work records.
        for code in ('ACHJ-094', 'SORA-649', 'BDA-220'):
            for name in (code, code.lower() + 'ch', '[FHD] ' + code + '.mp4'):
                tasks = {
                    'qbittorrent': {'name': name, 'category': '', 'tags': ''},
                    'gopeed': {'meta': {'res': {'name': name}}},
                    'aria2': {'bittorrent': {'info': {'name': name}}},
                }
                for client, task in tasks.items():
                    with self.subTest(client=client, name=name):
                        result = core.classify_task_media(task, client)
                        self.assertEqual(result['media_type'], 'jav')
                        self.assertTrue(result['jav_scrape_eligible'])

    def test_added_prefixes_preserve_ordinary_media_safety(self):
        for code in ('ACHJ-094', 'SORA-649', 'BDA-220'):
            cases = [
                ({'name': code, 'category': 'movies'}, 'tv_movie'),
                ({'name': code + '.S01E02'}, 'tv_movie'),
                ({'name': code + '.2024.1080p'}, 'tv_movie'),
                ({'name': code, 'tags': ['JAV', 'movies']}, 'unknown'),
                ({'name': 'NOT' + code}, 'unknown'),
            ]
            for task, expected in cases:
                with self.subTest(task=task):
                    result = core.classify_task_media(task, 'qbittorrent')
                    self.assertEqual(result['media_type'], expected)
                    self.assertFalse(result['jav_scrape_eligible'])

    def test_conservative_names_and_metadata(self):
        cases = [
            ({'name': 'ipx-585ch'}, 'jav'),
            ({'name': '[FHD]MIDE-506'}, 'jav'),
            ({'name': 'ABC-123'}, 'unknown'),
            ({'name': 'H264-1080 x265-2160 DTS-512'}, 'unknown'),
            ({'name': 'untitled'}, 'unknown'),
            ({'name': 'Tulsa.King.S02.COMPLETE.2160p.WEB-DL.H265'}, 'tv_movie'),
            ({'name': 'Doctor.Who.2005.Christmas.Special.2017.2160p.BluRay.x265'}, 'tv_movie'),
            ({'name': 'Some.Film.2024.1080p'}, 'tv_movie'),
            ({'name': 'Show.1x02'}, 'tv_movie'),
            ({'name': '剧名.第03集'}, 'tv_movie'),
            ({'name': 'SONE-573', 'category': 'movies'}, 'tv_movie'),
            ({'name': 'unknown', 'tags': 'jav'}, 'jav'),
            ({'name': 'unknown', 'category': 'tv-sonarr'}, 'tv_movie'),
            ({'name': 'unknown', 'tags': ['JAV', 'movies']}, 'unknown'),
            ({'name': 'SONE-573.S01E02'}, 'tv_movie'),
            ({'name': 'NOTSONE-573'}, 'unknown'),
        ]
        self.assertTrue(callable(getattr(core, 'classify_task_media', None)), 'Missing conservative classifier')
        for task, expected in cases:
            with self.subTest(task=task):
                result = core.classify_task_media(task, 'qbittorrent')
                self.assertEqual(result['media_type'], expected)
                self.assertEqual(result['jav_scrape_eligible'], expected == 'jav')
                self.assertTrue(result['media_type_reason'])


from unittest.mock import AsyncMock, patch


class TaskMediaIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_rows_classified_for_each_client_and_page(self):
        fixtures = {
            'qbittorrent': {'hash': 'q', 'name': 'SONE-573', 'category': 'movies'},
            'gopeed': {'id': 'g', 'name': 'SONE-573'},
            'aria2': {'gid': 'a', 'bittorrent': {'info': {'name': 'Show.S01E02'}}},
        }
        for client, task in fixtures.items():
            for status in ('running', 'done'):
                with self.subTest(client=client, status=status), patch.object(core, 'selected_download_client', AsyncMock(return_value=client)), patch.object(core, 'list_tasks', AsyncMock(return_value=[task])), patch.object(core, 'gopeed_api', AsyncMock(return_value={'data': task})):
                    rows = await core.task_display_rows(status)
                    expected = core.classify_task_media(task, client)
                    for key, value in expected.items():
                        self.assertEqual(rows[0].get(key), value)

    async def test_server_refuses_non_jav_before_touching_files(self):
        for name in ('Show.S01E02', 'ABC-123'):
            with self.subTest(name=name), patch.object(core, 'get_settings', AsyncMock(return_value={})), patch.object(core, '_task_detail_for_scrape', AsyncMock(return_value=('qbittorrent', {'name': name, 'content_path': '/downloads/test'}))), patch.object(core, '_resolve_existing_download_source') as resolve, patch.object(core, '_large_video_files_in_folder') as scan, patch.object(core, 'scrape_single_movie', AsyncMock()) as scrape, patch.object(core, '_cleanup_small_files_and_empty_dirs') as cleanup, patch.object(core, 'delete_task', AsyncMock()) as delete:
                with self.assertRaisesRegex(ValueError, 'JAV'):
                    await core.scrape_completed_task('test')
                resolve.assert_not_called()
                scan.assert_not_called()
                scrape.assert_not_called()
                cleanup.assert_not_called()
                delete.assert_not_called()

    async def test_jav_guard_keeps_existing_success_workflow(self):
        with patch.object(core, 'get_settings', AsyncMock(return_value={})), patch.object(core, '_task_detail_for_scrape', AsyncMock(return_value=('qbittorrent', {'name': 'SONE-573', 'content_path': '/downloads/SONE-573'}))), patch.object(core, '_resolve_existing_download_source', return_value='/downloads/SONE-573'), patch.object(core, '_task_folder_for_source', return_value='/downloads/SONE-573'), patch.object(core, '_large_video_files_in_folder', return_value=[{'path': '/downloads/SONE-573/SONE-573.mp4'}]), patch.object(core, 'scrape_single_movie', AsyncMock(return_value={'code': 'SONE-573'})) as scrape, patch.object(core, '_scrape_output_contains_code', return_value=True), patch.object(core, '_cleanup_small_files_and_empty_dirs', return_value={}) as cleanup, patch.object(core, 'delete_task', AsyncMock()) as delete:
            result = await core.scrape_completed_task('test')
            self.assertEqual(result['scraper']['code'], 'SONE-573')
            scrape.assert_awaited_once()
            cleanup.assert_called_once()
            delete.assert_not_called()


if __name__ == '__main__':
    unittest.main()

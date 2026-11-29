import asyncio
import importlib.util
import tempfile
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch


class OrdinaryServiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        path = Path(__file__).resolve().parents[1] / 'normal_media_service.py'
        self.assertTrue(path.exists(), 'Normal-media service has not been implemented')
        spec = importlib.util.spec_from_file_location('service_under_test', path)
        self.svc = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.svc)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / 'shows'
        self.source.mkdir()
        self.video = self.source / 'Show.S01' / 'Show.S01E01.mkv'
        self.video.parent.mkdir()
        self.video.write_bytes(b'test-video')
        self.svc.SOURCE_MAP = {'/show': str(self.source)}
        self.svc.SOURCE_ROOTS = [str(self.source)]
        self.core = SimpleNamespace(
            selected_download_client=AsyncMock(return_value='qbittorrent'),
            list_tasks=AsyncMock(return_value=[{'hash': 'abc', 'name': 'Show.S01', 'save_path': '/show', 'content_path': '/show/Show.S01', 'progress': 1.0, 'state': 'stoppedUP'}]),
            classify_task_media=lambda task, client: {'media_type': 'tv_movie'},
            qbittorrent_api=AsyncMock(return_value=[{'name': 'Show.S01/Show.S01E01.mkv', 'size': 10, 'progress': 1, 'priority': 1}]),
        )

    async def test_explicit_search_recovers_inference_and_clears_year(self):
        self.core.list_tasks.return_value[0]['name'] = 'S01'
        with patch.object(self.svc, 'metadata_search', AsyncMock(return_value=[])) as search:
            result = await self.svc.search(self.core, 'abc', 'Explicit Show', 'tv', 2020)
            self.assertEqual(result['query'], {'title': 'Explicit Show', 'kind': 'tv', 'year': 2020})
        self.core.list_tasks.return_value[0]['name'] = 'Show.2024.S02'
        with patch.object(self.svc, 'metadata_search', AsyncMock(return_value=[])) as search:
            result = await self.svc.search(self.core, 'abc', 'Show', 'tv', None)
            self.assertIsNone(result['query']['year'])
            search.assert_awaited_once_with(self.core, 'Show', 'tv', None)

    async def test_long_job_keeps_result_for_ttl_after_completion(self):
        import sys, types
        fake = types.ModuleType('normal_media')
        fake.move_plan = lambda *args: {'output_dir': '/shows/example'}
        item = {'context': {'task_id': 'abc'}, 'kind': 'tv', 'output': '/shows', 'metadata': {}, 'plan': {}}
        self.svc.JOBS['j'] = {'status': 'running', 'created': 1, 'result': None, 'error': None}
        self.core.get_settings = AsyncMock(return_value={})
        with patch.dict(sys.modules, {'normal_media': fake}), patch.object(self.svc, '_unchanged', AsyncMock()), patch.object(self.svc, '_output_root', return_value='/shows'), patch.object(self.svc, '_poster', AsyncMock(return_value=None)), patch.object(self.svc, '_stop_for_move', AsyncMock()), patch.object(self.svc, 'time', SimpleNamespace(monotonic=lambda: self.svc.TTL + 100)):
            await self.svc._run(self.core, item, 'j', ('qbittorrent', 'abc'))
            self.assertEqual(self.svc.job_status('j')['status'], 'done')
        with patch.object(self.svc, 'time', SimpleNamespace(monotonic=lambda: 2*self.svc.TTL + 101)):
            with self.assertRaises(ValueError):
                self.svc.job_status('j')

    async def test_service_includes_m2ts_mpg_mpeg_and_sup_subtitles(self):
        for extension in ('.m2ts', '.mpg', '.mpeg', '.sup'):
            p = self.video.with_suffix(extension)
            p.write_bytes(b'test-video')
            self.core.qbittorrent_api.return_value.append({'name': 'Show.S01/' + p.name, 'size': 10, 'progress': 1, 'priority': 1})
        context = await self.svc.load_task(self.core, 'abc')
        self.assertEqual(len(context['files']), 5)

    async def test_source_boundaries_are_exact_not_whole_library(self):
        context = await self.svc.load_task(self.core, 'abc')
        self.assertEqual(context['source_roots'], [str(self.video.parent)])

    async def test_exact_completed_task_files_and_mapping(self):
        context = await self.svc.load_task(self.core, 'abc')
        self.assertEqual(context['files'], [str(self.video)])
        self.core.list_tasks.assert_awaited_once_with('done', 'qbittorrent')
        self.assertEqual(self.video.read_bytes(), b'test-video')

    async def test_reject_incomplete_unknown_and_outside_paths(self):
        self.core.list_tasks.return_value = []
        with self.assertRaises(ValueError):
            await self.svc.load_task(self.core, 'abc')
        self.core.list_tasks.return_value = [{'hash': 'abc', 'name': 'Show.S01', 'save_path': '/show', 'content_path': '/show/Show.S01', 'progress': 1}]
        for info in [
            {'name': '../escape.mkv', 'size': 10, 'progress': 1},
            {'name': 'Other/episode.mkv', 'size': 10, 'progress': 1},
            {'name': 'Show.S01/Show.S01E01.mkv', 'size': 10, 'progress': .5},
            {'name': 'Show.S01/Show.S01E01.mkv', 'size': 99, 'progress': 1},
        ]:
            self.core.qbittorrent_api.return_value = [info]
            with self.subTest(info=info), self.assertRaises(ValueError):
                await self.svc.load_task(self.core, 'abc')
        self.core.classify_task_media = lambda task, client: {'media_type': 'jav'}
        with self.assertRaises(ValueError):
            await self.svc.load_task(self.core, 'abc')

    async def test_symlinks_and_partial_files_never_sources(self):
        self.video.unlink()
        outside = self.root / 'outside.mkv'
        outside.write_bytes(b'test-video')
        self.video.symlink_to(outside)
        with self.assertRaises(ValueError):
            await self.svc.load_task(self.core, 'abc')
        for path in ['/show', '/show/../outside.mkv', '/show/toBeSorted/a.mkv', '/show/f.part/a.mkv', '/show/a.mkv.!qB']:
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.svc.map_source(path)

    async def test_aria2_uses_only_selected_complete_files(self):
        self.core.selected_download_client.return_value = 'aria2'
        self.core.list_tasks.return_value = [{'gid': 'abc', 'status': 'complete', 'files': [{'path': '/show/Show.S01/Show.S01E01.mkv', 'length': '10', 'completedLength': '10', 'selected': 'true'}], 'bittorrent': {'info': {'name': 'Show.S01'}}}]
        result = await self.svc.load_task(self.core, 'abc')
        self.assertEqual(result['files'], [str(self.video)])
        self.core.list_tasks.return_value[0]['files'][0]['completedLength'] = '2'
        with self.assertRaises(ValueError):
            await self.svc.load_task(self.core, 'abc')

    async def test_preview_requires_server_owned_selection_and_unchanged_task(self):
        with self.assertRaises(ValueError):
            await self.svc.preview(self.core, 'abc', 'invented-token', 0)
        with self.assertRaises(ValueError):
            await self.svc.apply(self.core, 'abc', 'invented-token')
        with self.assertRaises(ValueError):
            self.svc.job_status('invented-job')

    async def test_remote_search_uses_chinese_provider_and_does_not_autoselect(self):
        calls = []
        async def request(core, method, endpoint, **kwargs):
            calls.append((method, endpoint, kwargs))
            return [{'Name': '电影A', 'ProductionYear': 2020, 'ProviderIds': {'Tmdb': '123'}}, {'Name': '电影B', 'ProviderIds': {'Tmdb': '456'}}]
        self.assertTrue(hasattr(self.svc, '_jellyfin_request'), 'Missing centralized metadata request helper')
        with patch.object(self.svc, '_jellyfin_request', request):
            results = await self.svc.metadata_search(self.core, 'Title', 'movie', 2020)
        self.assertEqual(len(results), 2)
        body = calls[0][2]['json']
        self.assertEqual(body['SearchInfo']['MetadataLanguage'], 'zh-CN')
        self.assertEqual(body['SearchProviderName'], 'TheMovieDb')

    async def test_episode_enrichment_merges_all_matching_series_only(self):
        async def request(core, method, endpoint, **kwargs):
            if method == 'POST':
                return [{'Name': 'Show', 'ProviderIds': {'Tmdb': '123', 'Imdb': 'tt123'}}]
            if endpoint == '/Items':
                return {'Items': [{'Id': 'series1', 'ProviderIds': {'Tmdb': '123'}}, {'Id': 'series2', 'ProviderIds': {'Tmdb': '123'}}, {'Id': 'wrong', 'ProviderIds': {'Tmdb': '999'}}], 'TotalRecordCount': 3}
            if endpoint == '/Shows/series1/Episodes':
                return {'Items': [{'Name': 'Pilot', 'ParentIndexNumber': 1, 'IndexNumber': 1, 'ProviderIds': {'Tmdb': '111'}}], 'TotalRecordCount': 1}
            if endpoint == '/Shows/series2/Episodes':
                return {'Items': [{'Name': 'Return', 'ParentIndexNumber': 2, 'IndexNumber': 1, 'ProviderIds': {'Tmdb': '222'}}], 'TotalRecordCount': 1}
            raise AssertionError('Unexpected endpoint ' + endpoint)
        self.assertTrue(hasattr(self.svc, 'metadata_details'), 'Missing episode metadata enrichment')
        with patch.object(self.svc, '_jellyfin_request', request):
            result = await self.svc.metadata_details(self.core, {'Name': 'Show', 'ProviderIds': {'Tmdb': '123'}}, 'tv')
        self.assertEqual([e['Name'] for e in result['Episodes']], ['Pilot', 'Return'])
        self.assertEqual([e['ProviderIds']['Tmdb'] for e in result['Episodes']], ['111', '222'])

    async def test_preview_apply_revalidates_and_deduplicates_without_deleting_sources(self):
        import sys
        import types
        from unittest.mock import Mock
        fake = types.ModuleType('normal_media')
        fake.infer_media_query = lambda *args: {'kind': 'tv', 'title': 'Show', 'year': None}
        fake.build_plan = Mock(return_value={'output_dir': str(self.source / 'Show'), 'kind': 'tv', 'files': [], 'nfo': [], 'skipped': []})
        fake.move_plan = Mock(return_value={'output_dir': str(self.source / 'Show'), 'videos': 1})
        metadata = {'Name': 'Show', 'ProviderIds': {'Tmdb': '123'}, 'ProductionYear': 2020}
        self.core.get_settings = AsyncMock(return_value={})
        with patch.dict(sys.modules, {'normal_media': fake}), patch.object(self.svc, 'metadata_search', AsyncMock(return_value=[metadata])), patch.object(self.svc, 'metadata_details', AsyncMock(return_value=metadata)), patch.object(self.svc, '_output_root', return_value=str(self.source)), patch.object(self.svc, '_poster', AsyncMock(return_value=None)), patch.object(self.svc, '_stop_for_move', AsyncMock()):
            search = await self.svc.search(self.core, 'abc')
            with self.assertRaises(ValueError):
                await self.svc.preview(self.core, 'wrong-task', search['search_token'], 0)
            preview = await self.svc.preview(self.core, 'abc', search['search_token'], 0)
            self.assertFalse(preview['source_preserved'])
            self.assertEqual(preview['operation'], 'move')
            first = await self.svc.apply(self.core, 'abc', preview['preview_token'])
            duplicate = await self.svc.apply(self.core, 'abc', preview['preview_token'])
            self.assertEqual(first['job_id'], duplicate['job_id'])
            worker = self.svc.JOBS[first['job_id']]['worker']
            await worker
            self.assertEqual(self.svc.job_status(first['job_id'])['status'], 'done')
            fake.move_plan.assert_called_once()
            self.assertEqual(self.video.read_bytes(), b'test-video')
            another = await self.svc.search(self.core, 'abc')
            self.video.write_bytes(b'changed')
            with self.assertRaises(ValueError):
                await self.svc.preview(self.core, 'abc', another['search_token'], 0)

    async def test_gopeed_manifest_folder_override_and_fresh_completion(self):
        self.core.selected_download_client.return_value = 'gopeed'
        self.core.list_tasks.return_value = [{'id': 'CaseSensitive', 'name': 'Show.S01', 'status': 'done'}]
        full = {'id': 'CaseSensitive', 'status': 'done', 'meta': {'opts': {'path': '/show', 'name': 'Show.S01', 'selectFiles': [0]}, 'res': {'name': 'OriginalFolder', 'files': [{'name': 'Show.S01E01.mkv', 'path': '', 'size': 10}]}}}
        self.core.gopeed_api = AsyncMock(return_value={'data': full})
        wrong = self.source / 'Show.S01E01.mkv'
        wrong.write_bytes(b'test-video')
        context = await self.svc.load_task(self.core, 'CaseSensitive')
        self.assertEqual(context['files'], [str(self.video)])
        with self.assertRaises(ValueError):
            await self.svc.load_task(self.core, 'casesensitive')
        nested = self.video.parent / 'Episodes'
        nested.mkdir()
        self.video.rename(nested / self.video.name)
        full['meta']['res']['files'][0]['path'] = 'Episodes'
        self.assertEqual((await self.svc.load_task(self.core, 'CaseSensitive'))['files'], [str(nested / self.video.name)])
        full['status'] = 'running'
        with self.assertRaises(ValueError):
            await self.svc.load_task(self.core, 'CaseSensitive')
        full['status'] = 'done'
        full['meta']['res']['files'] = []
        with self.assertRaises(ValueError):
            await self.svc.load_task(self.core, 'CaseSensitive')

    async def test_task_identity_is_canonical_and_conflicting_preview_is_rejected(self):
        ctx = await self.svc.load_task(self.core, 'ABC')
        self.assertEqual(ctx['task_id'], 'abc')
        self.svc.PREVIEWS['second'] = {'context': ctx, 'created': self.svc.time.monotonic()}
        self.svc.ACTIVE[('qbittorrent', 'abc')] = 'already-running'
        self.svc.JOBS['already-running'] = {'status': 'running'}
        with self.assertRaises(ValueError):
            await self.svc.apply(self.core, 'ABC', 'second')


if __name__ == '__main__':
    unittest.main()

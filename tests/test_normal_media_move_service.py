"""Move workflow tests; synthetic sources and mocked downloader effects only."""
import importlib.util
import sys
import time
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch


class MoveServiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        path = Path(__file__).resolve().parents[1] / 'normal_media_service.py'
        spec = importlib.util.spec_from_file_location('move_service_under_test', path)
        self.service = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.service)
        self.context = {'client': 'qbittorrent', 'task_id': 'abc', 'signature': [], 'files': [], 'source_roots': []}
        self.item = {'context': self.context, 'created': time.monotonic(), 'output': '/shows', 'kind': 'tv', 'metadata': {}, 'plan': {'output_dir': '/shows/Show'}}
        self.core = types.SimpleNamespace(get_settings=AsyncMock(return_value={}), qbittorrent_api=AsyncMock(return_value={'ok': True}), list_tasks=AsyncMock(return_value=[]))
        self.service.JOBS['j'] = {'status': 'running', 'result': None, 'error': None}
        self.fake = types.ModuleType('normal_media')
        self.fake.execute_plan = Mock(side_effect=AssertionError('source-preserving import must not be called'))
        self.fake.move_plan = Mock(return_value={'output_dir': '/shows/Show', 'moved': 1, 'source_removed': 1})

    async def test_move_is_used_only_after_quiesce_and_revalidation(self):
        order = []
        async def stop(core, context): order.append('stop')
        async def unchanged(core, context): order.append('check'); return context
        def move(*args): order.append('move'); return {'moved': 1, 'source_removed': 1}
        self.fake.move_plan.side_effect = move
        with patch.dict(sys.modules, {'normal_media': self.fake}), patch.object(self.service, '_stop_for_move', stop, create=True), patch.object(self.service, '_unchanged', unchanged), patch.object(self.service, '_poster', AsyncMock(return_value=None)), patch.object(self.service, '_output_root', return_value='/shows'):
            await self.service._run(self.core, self.item, 'j', ('qbittorrent','abc'))
        self.assertEqual(self.service.JOBS['j']['status'], 'done')
        self.assertIn('stop', order)
        self.assertLess(order.index('stop'), order.index('move'))
        self.assertEqual(order[-2:], ['check', 'move'])
        self.fake.execute_plan.assert_not_called()

    async def test_stop_failure_never_moves_or_deletes_files(self):
        with patch.dict(sys.modules, {'normal_media': self.fake}), patch.object(self.service, '_stop_for_move', AsyncMock(side_effect=ValueError('Cannot stop seeding')), create=True), patch.object(self.service, '_unchanged', AsyncMock(return_value=self.context)), patch.object(self.service, '_poster', AsyncMock(return_value=None)), patch.object(self.service, '_output_root', return_value='/shows'):
            await self.service._run(self.core, self.item, 'j', ('qbittorrent','abc'))
        self.assertEqual(self.service.JOBS['j']['status'], 'error')
        self.fake.move_plan.assert_not_called()
        self.fake.execute_plan.assert_not_called()

    async def test_repeated_apply_after_source_move_returns_existing_job(self):
        self.service.PREVIEWS['p'] = {**self.item, 'job_id': 'j'}
        self.service.JOBS['j']['status'] = 'done'
        with patch.object(self.service, '_unchanged', AsyncMock(side_effect=ValueError('Source already moved'))) as check:
            result = await self.service.apply(self.core, 'abc', 'p')
        self.assertEqual(result, {'job_id':'j','status':'done'})
        check.assert_not_awaited()

    async def test_partial_move_failure_keeps_structured_recovery_result(self):
        class PartialError(Exception):
            result = {'moved': 1, 'source_removed': 1, 'remaining_sources': ['/shows/raw/e2.mkv']}
        self.fake.move_plan.side_effect = PartialError('Source cleanup failed; outputs retained')
        with patch.dict(sys.modules, {'normal_media': self.fake}), patch.object(self.service, '_stop_for_move', AsyncMock(), create=True), patch.object(self.service, '_unchanged', AsyncMock(return_value=self.context)), patch.object(self.service, '_poster', AsyncMock(return_value=None)), patch.object(self.service, '_output_root', return_value='/shows'):
            await self.service._run(self.core, self.item, 'j', ('qbittorrent','abc'))
        result = self.service.job_status('j')
        self.assertEqual(result['status'], 'error')
        self.assertEqual(result['result'], PartialError.result)

    async def test_qbittorrent_stop_uses_fixed_client_and_verifies_state(self):
        self.assertTrue(callable(getattr(self.service, '_stop_for_move', None)), 'Missing downloader stop guard')
        self.core.qbittorrent_api.side_effect = [
            [{'hash': 'abc', 'progress': 1, 'state': 'uploading'}],
            {'error': 'HTTP 404'}, {'ok': True},
            [{'hash': 'abc', 'progress': 1, 'state': 'stoppedUP'}],
        ]
        await self.service._stop_for_move(self.core, self.context)
        endpoints = [call.args[0] for call in self.core.qbittorrent_api.await_args_list]
        self.assertEqual(endpoints, ['torrents/info','torrents/pause','torrents/stop','torrents/info'])
        self.assertEqual(self.core.qbittorrent_api.await_args_list[2].kwargs['data'], {'hashes':'abc'})
        self.core.qbittorrent_api.side_effect = [[{'hash':'abc','progress':0.5,'state':'downloading'}]]
        with self.assertRaises(ValueError):
            await self.service._stop_for_move(self.core,self.context)

    async def test_record_removal_is_opt_in_and_never_deletes_data(self):
        self.core.get_settings.return_value = {'scrape_remove_task_after_success': True}
        with patch.dict(sys.modules, {'normal_media': self.fake}), patch.object(self.service, '_stop_for_move', AsyncMock(), create=True), patch.object(self.service, '_unchanged', AsyncMock(return_value=self.context)), patch.object(self.service, '_poster', AsyncMock(return_value=None)), patch.object(self.service, '_output_root', return_value='/shows'):
            await self.service._run(self.core, self.item, 'j', ('qbittorrent','abc'))
        self.core.qbittorrent_api.assert_awaited_once_with('torrents/delete', method='POST', data={'hashes':'abc','deleteFiles':'false'})
        self.core.list_tasks.assert_awaited_once_with('done','qbittorrent')
        self.assertTrue(self.service.job_status('j')['result']['task_record_removed'])

    async def test_move_result_survives_post_move_settings_failure(self):
        self.core.get_settings.side_effect = [{}, RuntimeError('settings unavailable after move')]
        with patch.dict(sys.modules, {'normal_media': self.fake}), patch.object(self.service, '_stop_for_move', AsyncMock()), patch.object(self.service, '_unchanged', AsyncMock(return_value=self.context)), patch.object(self.service, '_poster', AsyncMock(return_value=None)), patch.object(self.service, '_output_root', return_value='/shows'):
            await self.service._run(self.core, self.item, 'j', ('qbittorrent', 'abc'))
        self.assertEqual(self.service.job_status('j')['status'], 'done')
        self.assertEqual(self.service.job_status('j')['result']['source_removed'], 1)
        self.fake.move_plan.assert_called_once()

    async def test_running_preview_survives_ttl_and_capacity_pruning(self):
        self.service.PREVIEWS['p'] = {**self.item, 'created': 0, 'job_id': 'j'}
        self.service.JOBS['j']['created'] = 0
        for index in range(220):
            self.service.PREVIEWS[str(index)] = {**self.item, 'created': 0}
        with patch.object(self.service, 'time', types.SimpleNamespace(monotonic=lambda: 9000)), patch.object(self.service, '_unchanged', AsyncMock(side_effect=AssertionError('Already moving'))):
            result = await self.service.apply(self.core, 'abc', 'p')
            self.assertEqual(result, {'job_id': 'j', 'status': 'running'})
            self.service.JOBS['j'].update(status='done', completed=9000)
            result = await self.service.apply(self.core, 'abc', 'p')
            self.assertEqual(result['status'], 'done')
        with patch.object(self.service, 'time', types.SimpleNamespace(monotonic=lambda: 9000+self.service.TTL+1)):
            with self.assertRaises(ValueError):
                await self.service.apply(self.core, 'abc', 'p')

    async def test_preview_declares_explicit_move_semantics(self):
        self.service.SEARCHES['s'] = {'context': self.context, 'candidates':[{'Name':'Show','ProviderIds':{'Tmdb':'1'}}], 'kind':'tv', 'created':time.monotonic()}
        self.fake.build_plan = Mock(return_value={'output_dir':'/shows/Show','files':[]})
        with patch.dict(sys.modules, {'normal_media':self.fake}), patch.object(self.service,'_unchanged',AsyncMock(return_value=self.context)), patch.object(self.service,'metadata_details',AsyncMock(return_value={})), patch.object(self.service,'_output_root',return_value='/shows'):
            result = await self.service.preview(self.core,'abc','s',0)
        self.assertEqual(result['operation'], 'move')
        self.assertFalse(result['source_preserved'])
        self.assertTrue(result['source_removed_after_verification'])


if __name__ == '__main__':
    unittest.main()

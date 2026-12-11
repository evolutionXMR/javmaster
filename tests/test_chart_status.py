import asyncio
import unittest
from contextlib import ExitStack
from unittest.mock import patch, AsyncMock
import web


class ChartStatus(unittest.IsolatedAsyncioTestCase):
    async def test_both_routes_attach_current_state_without_changing_snapshot(self):
        codes = ['TEST-'+str(i) for i in range(5)]
        snapshot = {'items':[{'code':k,'image':'original'} for k in codes], 'stale':True}
        with ExitStack() as st:
            def mock(obj,k,result): return st.enter_context(patch.object(obj,k,AsyncMock(return_value=result)))
            mock(web.most_wanted,'chart',snapshot); mock(web.app_core,'get_settings',{'preview_images':False})
            watch=mock(web.app_core,'get_code_watchlist',[codes[0]])
            jf=mock(web.app_core,'jellyfin_codes_presence',{codes[1]:{'in_jellyfin':True},codes[4]:{'error':'offline'}})
            dl=mock(web.app_core,'download_codes_presence',{codes[1]:{'download_done':True},codes[2]:{'downloading':True}})
            for fn in (web.api_most_wanted, web.api_best_rated, web.api_most_wanted_refresh,web.api_best_rated_refresh):
                result=(await fn())['data']; rows=result['items'];self.assertTrue(result['stale']); self.assertEqual([r['code'] for r in rows],codes)
                self.assertTrue(rows[0]['in_watchlist']); self.assertTrue(rows[1]['download_done'] and rows[1]['in_jellyfin']); self.assertTrue(rows[2]['downloading']); self.assertTrue(rows[4]['jellyfin_unavailable']); self.assertFalse(rows[3]['in_watchlist']); self.assertEqual(rows[3]['image'],''); self.assertNotIn('in_watchlist',snapshot['items'][0]); self.assertEqual(snapshot['items'][0]['image'],'original')
            self.assertEqual(watch.await_count,4); self.assertEqual(jf.await_count,4); self.assertEqual(dl.await_count,4)

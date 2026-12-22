import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, AsyncMock
from datetime import date
from types import SimpleNamespace
import html
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("ALLOWED_USER_IDS","123456")
import ofp_text as ofp
import portal_ofp
import bot
import route_db

# Synthetic airports and coordinates, no airline documents or personal information.
SAMPLE = """START OF OFP/AZO1234/AAAA BBBB/DATE 22-12-2026 TIME 2200
TRIP FUEL BBBB 00.20 1000
TAXI 00.10 250
FL 310
FLIGHT TIMES: EOBT: 2355
AWY ROUTE LAT MTK DIST FL TAS GS WD ET EST ETO
MEA WPT FREQY LONG TTK DTGO TDEV MAC FIR WS TT USED ATO
AAAA EXAMPLE AIRPORT DEPART
               N4000.0 5.4
               E04000.0 60 0.3
DCT FIXAA      N4030.0 000 30 310 437 450 180 4 4.8
    FIXAA      E04000.0 000 30 M03 750 22 010 0.6
DCT XYZ FIR    N4030.0 000 0 310 437 450 180 0 4.8
    *CCCC      E04000.0 000 30 M03 750 22 010 0.6
DCT EXAMPLE    N4100.0 000 30 DSC 340 350 180 5 4.0
    BBBB       E04000.0 000 0 DES 22 020 1.0
GREAT CIRCLE DISTANCE 60NM
ROUTE TO THE 1-ST ALTERNATE
AWY ROUTE LAT MTK DIST FL TAS GS WD ET EST ETO
MEA WPT FREQY LONG TTK DTGO TDEV MAC FIR WS TT USED ATO
DCT EXTRA      N4200.0 000 60 310 437 450 180 4 4.8
    CCCC       E04000.0 000 0 DES 22 030 0.6
"""

class TestOFP(unittest.TestCase):
    def test_primary_only(self):
        plan = ofp.parse_text(SAMPLE)
        self.assertEqual(plan["flight"],"A41234")
        self.assertEqual(plan["route_str"],"AAAA FIXAA BBBB")
        self.assertEqual(plan["header_distance_nm"],60)
        self.assertEqual(plan["cruise_fl"],310)
        self.assertEqual(plan["trip_time_min"],20)
        self.assertEqual(plan["suggested_dep_utc"].strftime("%Y-%m-%d %H:%M"),"2026-12-23 00:05")
        self.assertEqual(plan["route_points"][1],("FIXAA",40.5,40.0))
        self.assertNotIn("CCCC",plan["route_str"])

    def test_missing_arrival(self):
        with self.assertRaises(ofp.OFPError):
            ofp.parse_text(SAMPLE.split("DCT EXAMPLE")[0]+"…")

    def test_missing_longitude(self):
        with self.assertRaises(ofp.OFPError):
            ofp.parse_text(SAMPLE.replace("    FIXAA      E04000.0 000 30 M03 750 22 010 0.6",""))

    def test_wrong_distance_and_coord(self):
        with self.assertRaises(ofp.OFPError):
            ofp.parse_text(SAMPLE.replace("000 30 M03","000 59 M03"))
        with self.assertRaises(ofp.OFPError):
            ofp.parse_text(SAMPLE.replace("N4030.0","N4060.0"))
        with self.assertRaises(ofp.OFPError):
            ofp.parse_text(SAMPLE.replace("N4030.0","N5030.0"))

    def test_portal_page_selector(self):
        path="/ops/ops_info_detail-1/id-123/nr-A41234/dtv-22.12.2026/nu-1/id_reis-456"
        alt="/ops/ops_info_detail-1/id-999/nr-A41235/dtv-22.12.2026/nu-1/id_reis-457"
        page=f"""<table><tr onclick="load_content_to_dialog('{alt}','other')"></tr>
        <tr onclick="load_content_to_dialog('https://evil.example{path}','bad')"></tr>
        <tr onclick="load_content_to_dialog('{path}','ok')"></tr></table>"""
        self.assertEqual(portal_ofp.find_flight_detail(page,"AZO1234",date(2026,12,22)),path)
        with self.assertRaises(portal_ofp.PortalSelectionError):
            portal_ofp.find_flight_detail(page,"A41234",date(2026,12,23))
        with self.assertRaises(portal_ofp.PortalSelectionError):
            portal_ofp.find_flight_detail(page.replace("id-123","id-123",1)+page.replace("id-123","id-124"),"A41234",date(2026,12,22))
        detail=f"<div>Other private information</div><pre class='print-content'>{html.escape(SAMPLE)}</pre>"
        self.assertEqual(portal_ofp.extract_ofp_text(detail),SAMPLE)
        self.assertNotIn("private information",portal_ofp.extract_ofp_text(detail))

class TestOFPWorkflow(unittest.IsolatedAsyncioTestCase):
    async def test_preview_confirmation_override(self):
        with tempfile.TemporaryDirectory() as root:
            uid=759321
            msg=SimpleNamespace(reply_text=AsyncMock(),reply_photo=AsyncMock(),text="")
            status=SimpleNamespace(edit_text=AsyncMock())
            msg.reply_text.return_value=status
            update=SimpleNamespace(effective_user=SimpleNamespace(id=uid),effective_message=msg)
            bot.PENDING_ROUTE_CONFIRM.pop(uid,None)
            try:
                with patch.object(bot,"BASE_DIR",root),patch.object(bot,"ALLOW_PUBLIC",True), \
                     patch.object(bot,"_user_point_db",return_value={}), \
                     patch.object(bot,"_locked_saved_map",return_value=(b"map",60)) as render, \
                     patch.object(bot,"_run_and_send_weather",new=AsyncMock()) as weather:
                    await bot._preview_ofp(update,SAMPLE,status)
                    self.assertIn(uid,bot.PENDING_ROUTE_CONFIRM)
                    cap=msg.reply_photo.call_args.kwargs["caption"]
                    self.assertIn("A41234",cap)
                    self.assertIn("23:55 UTC",cap)
                    self.assertIn("00:05 UTC",cap)
                    self.assertIn("FL310",cap)
                    self.assertIsNone(route_db.get_route("AAAA","BBBB",bot._user_db_path(uid)))
                    self.assertEqual(render.call_args.args[2],ofp.parse_text(SAMPLE)["route_points"])
                    msg.text="350 1500"
                    await bot.handle_text(update,SimpleNamespace())
                    kwargs=weather.call_args.kwargs
                    self.assertEqual(kwargs["cruise_fl"],350)
                    self.assertEqual(kwargs["dep_utc"],"2026-12-23T15:00Z")
                    self.assertIsNone(kwargs["arr_utc"])
                    rec=route_db.get_route("AAAA","BBBB",bot._user_db_path(uid))
                    self.assertEqual(route_db.to_tuple_points(rec),ofp.parse_text(SAMPLE)["route_points"])
            finally:
                bot.PENDING_ROUTE_CONFIRM.pop(uid,None)
                bot.USER_SESSIONS.pop(uid,None)

if __name__=="__main__":
    unittest.main()

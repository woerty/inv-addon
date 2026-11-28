"""Fuettern: ein Tipp auf die Menge traegt ein, fuer das gewaehlte Futter."""
import time
import unittest

from scannerlib.screens import Screens, fmt_amount, fmt_portion
from tests.helpers import CAT_STATUS, FakeCatAPI, make_app


def _mitte(rect):
    return (rect[0] + rect[2]) // 2, (rect[1] + rect[3]) // 2


class Basis(unittest.TestCase):
    def _warte(self, bedingung, timeout=3.0):
        ende = time.time() + timeout
        while not bedingung() and time.time() < ende:
            time.sleep(0.005)
        self.assertTrue(bedingung(), "Zeitueberlauf")

    def _offen(self, api=None):
        """App mit geoeffnetem und geladenem Fuetter-Bildschirm."""
        app = make_app(api or FakeCatAPI(), last_entry=None)
        app.screens = Screens(app.theme)
        app.render()
        app.handle_touch(*_mitte(app._rects["feed"]), "touch_up")
        self._warte(lambda: not app._feed_fetch_running)
        app.render()
        return app

    def _tipp(self, app, key, i=None):
        rect = app._rects[key] if i is None else app._rects[key][i]
        app.handle_touch(*_mitte(rect), "touch_up")
        self._warte(lambda: not app.feed_busy)
        self._warte(lambda: not app._feed_fetch_running)
        app.render()


class TestFormat(unittest.TestCase):
    def test_mengen(self):
        for wert, text in ((2, "2"), (2.0, "2"), (0.5, "½"), (1.5, "1½"),
                           (0.25, "¼"), (2.75, "2¾"), (0.3, "0,3"), (12.34, "12,34")):
            self.assertEqual(fmt_amount(wert), text)

    def test_portion(self):
        self.assertEqual(fmt_portion(0.5, "Beutel", "Nass"), "½ Beutel Nass")
        self.assertEqual(fmt_portion(40, "g", "Trocken"), "40 g Trocken")
        self.assertEqual(fmt_portion(2, "", "Nass"), "2 Nass")


class TestFuettern(Basis):
    def test_pfote_oeffnet_den_bildschirm_und_laedt(self):
        app = self._offen()
        self.assertEqual(app.screen, "feed")
        self.assertEqual(len(app._rects["ffoods"]), 3)
        self.assertEqual(len(app._rects["famounts"]), 3)       # Nass: ½, 1, 2
        view = app._rendered_feed
        self.assertEqual(view["last_line"], "Vor 2 h · 1 Beutel Nass")
        self.assertEqual(view["today_line"], "Heute: 1½ Beutel Nass · 40 g Trocken")

    def test_ein_tipp_auf_die_menge_traegt_ein(self):
        app = self._offen()
        self._tipp(app, "famounts", 0)
        self.assertEqual(app.api.fed, [(1, 0.5)])
        self.assertEqual(app.feed_result["kind"], "ok")
        self.assertEqual(app.feed_result["name"], "½ Beutel Nass")
        self.assertIn("feed_undo", app._rects)
        self.assertNotIn("famounts", app._rects)

    def test_anderes_futter_zeigt_dessen_mengen(self):
        app = self._offen()
        self._tipp(app, "ffoods", 1)                    # Trocken
        self.assertEqual(len(app._rects["famounts"]), 4)
        self.assertEqual(app._rendered_feed["unit"], "g")
        self._tipp(app, "famounts", 3)
        self.assertEqual(app.api.fed, [(2, 50)])
        self.assertEqual(app.feed_result["name"], "50 g Trocken")

    def test_rueckgaengig_loescht_genau_den_neuen_eintrag(self):
        app = self._offen()
        self._tipp(app, "famounts", 1)
        self._tipp(app, "feed_undo")
        self.assertEqual(app.api.deleted, [100])
        self.assertEqual(app.feed_result["meta"], "zurückgenommen")
        self.assertNotIn("feed_undo", app._rects)

    def test_gescheiterte_ruecknahme_bleibt_wiederholbar(self):
        app = self._offen(FakeCatAPI(delete_status=None))
        self._tipp(app, "famounts", 1)
        self._tipp(app, "feed_undo")
        self.assertEqual(app.feed_result["kind"], "err")
        self.assertEqual(app.feed_id, 100)
        self.assertIn("feed_undo", app._rects)

    def test_keine_verbindung_beim_eintragen(self):
        app = self._offen(FakeCatAPI(feed_status=None))
        self._tipp(app, "famounts", 1)
        self.assertEqual(app.feed_result["kind"], "err")
        self.assertFalse(app.feed_result["undoable"])
        self.assertEqual(app.api.fed, [])

    def test_tipp_auf_die_karte_bringt_die_mengen_zurueck(self):
        app = self._offen()
        self._tipp(app, "famounts", 1)
        self._tipp(app, "feed_dismiss")
        self.assertIsNone(app.feed_result)
        self.assertIn("famounts", app._rects)

    def test_karte_verschwindet_von_selbst(self):
        app = self._offen()
        self._tipp(app, "famounts", 1)
        app._advance(0.03, app.feed_result_until + 0.1)
        self.assertIsNone(app.feed_result)

    def test_erneutes_oeffnen_waehlt_wieder_das_erste_futter(self):
        app = self._offen()
        self._tipp(app, "ffoods", 2)
        self._tipp(app, "back")
        self.assertEqual(app.screen, "scan")
        self._tipp(app, "feed")
        self._tipp(app, "famounts", 1)
        self.assertEqual(app.api.fed, [(1, 1)])

    def test_abruf_gescheitert_zeigt_keine_knoepfe(self):
        app = self._offen(FakeCatAPI(status=None))
        self.assertNotIn("famounts", app._rects)
        self.assertFalse(app.api_ok)
        self.assertIn("back", app._rects)

    def test_kein_futter_angelegt(self):
        app = self._offen(FakeCatAPI(status=dict(CAT_STATUS, foods=[])))
        self.assertNotIn("famounts", app._rects)

    def test_noch_nie_gefuettert(self):
        app = self._offen(FakeCatAPI(status=dict(CAT_STATUS, last=None, today=[])))
        view = app._rendered_feed
        self.assertEqual(view["last_line"], "Noch nichts eingetragen")
        self.assertEqual(view["today_line"], "Heute noch nichts")

    def test_alter_zaehlt_ohne_neuen_abruf_weiter(self):
        app = self._offen()
        view = app._feed_view(app.feed_fetched_at + 3600)
        self.assertTrue(view["last_line"].startswith("Vor 3 h"))

    def test_scan_verlaesst_den_bildschirm_und_bucht(self):
        app = self._offen()
        app.handle_barcode("111")
        self._warte(lambda: not app.booking)
        self.assertEqual(app.screen, "scan")
        self.assertEqual(app.api.calls, [("out", "111")])


if __name__ == "__main__":
    unittest.main()

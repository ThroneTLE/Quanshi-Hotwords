"""Synthetic data only. No live settings, IME data, or network."""
import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path
import hotwords as h

class TestWords(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.addCleanup(tmp.cleanup)
        self.base=Path(tmp.name)
        self.db=h.connect(self.base)
        self.addCleanup(self.db.close)
        self.day=dt.date(2026,12,22)
        self.d=self.day.isoformat()

    def test_sync_increment(self):
        h.sync(self.db,self.base)
        p=self.base/"inbox"/(self.d+".txt")
        p.write_text("调试香橙派。\n调试香橙派。\n",encoding="utf-8-sig")
        q=self.base/"inbox"/"2026-12-21.txt"
        q.write_text("香橙派测试。",encoding="utf8")
        self.assertEqual(h.sync(self.db,self.base)["new"],2)
        self.assertEqual(h.sync(self.db,self.base)["new"],0)
        self.assertIn(("香橙派",2,2),[r[:3] for r in h.ranked(self.db,self.day)])
        p.write_text("调试香橙派。\n新增一条\n",encoding="utf8")
        self.assertEqual(h.sync(self.db,self.base)["new"],1)
        self.assertFalse(h.ranked(self.db,self.day+dt.timedelta(days=61)))
        self.assertFalse((h.export(self.db,self.base)/"glossary.txt").read_text())

    def test_reject_sensitive(self):
        r=h.ingest(self.db,self.d,["密码 123456","https://example.org", "a@b.com","手机12345678900","API_KEY=private"])
        self.assertEqual(r["skipped"],5)
        self.assertEqual(self.db.execute("SELECT count(*) FROM hits").fetchone()[0],0)

    def test_terms(self):
        h.review(self.db,"香橙派","小智、开发板","江城派，香城派")
        h.review(self.db,"AS5600")
        x=json.loads((h.export(self.db,self.base)/"hotwords.json").read_text("utf8"))
        self.assertEqual(x["term_rules"],"小智,开发板|香橙派|江城派,香城派")
        self.assertEqual(x["glossary"],"AS5600,香橙派")
        for bad in [("错误|写法",),("香橙派","主题",""),("香橙派","主题","香橙派")]:
            with self.assertRaises(ValueError): h.review(self.db,*bad)
        h.review(self.db,"香橙派",reject=True)
        h.ingest(self.db,self.d,["香橙派"])
        self.assertEqual(h.accepted(self.db),[("AS5600","","")])
        self.assertFalse(self.db.execute("SELECT * FROM hits WHERE word='香橙派'").fetchone())

    def test_normalize(self):
        h.ingest(self.db,self.d,["ＡＳ５６００板","AS5600板","AS5600传感器","测试AS5600"])
        self.assertEqual(h.ranked(self.db,self.day)[0][:3],("AS5600",1,3))

if __name__=="__main__":
    unittest.main()

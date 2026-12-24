# -*- coding: utf-8 -*-
"""核心逻辑单元测试：python -m unittest discover -s tests -v"""
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import media_metadata_to_zhcn as mod  # noqa: E402


class FakeMedia:
    def __init__(self, title="", title_sort="", media_type="movie", tags=None):
        self.title = title
        self.titleSort = title_sort
        self.type = media_type
        self.key = "/library/metadata/1"
        self.tags = tags or {}
        self.edits = []      # (kind, args)
        self.reloads = 0

    def editField(self, field, value, locked=True):
        self.edits.append(("field", field, value, locked))
        if field == "titleSort":
            self.titleSort = value
        return self

    def editTags(self, tag, items, locked=True, remove=False):
        self.edits.append(("tags", tag, list(items), locked, remove))
        return self

    def reload(self, **kwargs):
        self.reloads += 1
        return self


class TestHelpers(unittest.TestCase):
    def test_has_chinese(self):
        self.assertTrue(mod.has_chinese("复仇者联盟"))
        self.assertFalse(mod.has_chinese("Avengers"))
        self.assertFalse(mod.has_chinese(""))
        self.assertFalse(mod.has_chinese(None))

    def test_convert_sort_to_pinyin(self):
        self.assertEqual(mod.convert_sort_to_pinyin("复仇者联盟"), "F C Z L M".replace(" ", ""))
        self.assertEqual(mod.convert_sort_to_pinyin("流浪地球2"), "LLDQ2")
        self.assertEqual(mod.convert_sort_to_pinyin("重庆森林"), "CQSL")
        # 英文与全角标点
        self.assertEqual(mod.convert_sort_to_pinyin("大话西游：月光宝盒"), "DHXY:YGBH")

    def test_convert_tags_order_and_dedup(self):
        trans = {"Action": "动作", "Sci-Fi": "科幻", "Science Fiction": "科幻"}
        result = mod.convert_tags_to_chinese(["Science Fiction", "Action", "Unknown"], trans)
        self.assertEqual(result, ["科幻", "动作", "Unknown"])

    def test_str2bool(self):
        for v in ("true", "True", "1", "yes", "on"):
            self.assertTrue(mod.str2bool(v))
        for v in ("false", "False", "0", "no", "off"):
            self.assertFalse(mod.str2bool(v))
        with self.assertRaises(Exception):
            mod.str2bool("maybe")


class TestConfig(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.cfg_file = self.dir / "config.yaml"
        self.cfg_file.write_text(
            "auth:\n  baseurl: 'http://plex.local:32400'\n  token: 'tok'\n"
            "daysAgo: 3\nsortTitle: false\ntransTags: true\ntagsFile: 'tags.yaml'\n"
            "allowLibs:\n  movie:\n    movie: true\n    collection: false\n"
            "allowTags:\n  Genre: true\n  Director: false\n  Unknown: true\n",
            encoding="utf-8",
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_load_from_file(self):
        cfg, libs, tags = mod.load_config(["--configfile", str(self.cfg_file)])
        self.assertEqual(cfg.baseurl, "http://plex.local:32400")
        self.assertEqual(cfg.token, "tok")
        self.assertEqual(cfg.days_ago, 3)
        self.assertFalse(cfg.sort_title)
        self.assertTrue(cfg.trans_tags)
        self.assertEqual(libs, {"movie": ["movie"]})
        self.assertEqual(tags, {"Genre": "genres"})

    def test_cli_overrides_file(self):
        cfg, _, _ = mod.load_config([
            "--configfile", str(self.cfg_file),
            "--baseurl", "http://other:32400",
            "--sortTitle", "true",
            "--daysAgo", "7",
        ])
        self.assertEqual(cfg.baseurl, "http://other:32400")
        self.assertEqual(cfg.token, "tok")
        self.assertTrue(cfg.sort_title)
        self.assertEqual(cfg.days_ago, 7)

    def test_missing_auth_raises(self):
        with self.assertRaises(SystemExit):
            mod.load_config(["--configfile", str(self.dir / "not_exists.yaml")])


class TestTags(unittest.TestCase):
    def test_local_tags(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "t.yaml"
            p.write_text('"Action": "动作"\n', encoding="utf-8")
            data = mod.load_tags(str(p))
            self.assertEqual(data, {"Action": "动作"})

    def test_url_tags(self):
        resp = mock.Mock()
        resp.text = '"Action": "动作"\n'
        resp.raise_for_status = mock.Mock()
        session = mock.Mock()
        session.get.return_value = resp
        data = mod.load_tags("https://example.com/tags.yaml", session)
        self.assertEqual(data, {"Action": "动作"})
        session.get.assert_called_once()
        self.assertIn("timeout", session.get.call_args.kwargs)


class TestOps(unittest.TestCase):
    def test_op_sort_chinese(self):
        m = FakeMedia(title="流浪地球", title_sort="流浪地球")
        self.assertTrue(mod.op_sort(m))
        self.assertEqual(m.titleSort, "LLDQ")
        self.assertEqual(m.edits, [("field", "titleSort", "LLDQ", True)])

    def test_op_sort_skip_non_chinese(self):
        m = FakeMedia(title="Avengers", title_sort="Avengers")
        self.assertFalse(mod.op_sort(m))
        self.assertEqual(m.edits, [])

    def test_op_sort_idempotent(self):
        m = FakeMedia(title="流浪地球", title_sort="LLDQ")
        self.assertFalse(mod.op_sort(m))
        self.assertEqual(m.edits, [])

    def test_op_sort_dry_run(self):
        m = FakeMedia(title="流浪地球", title_sort="流浪地球")
        self.assertTrue(mod.op_sort(m, dry_run=True))
        self.assertEqual(m.edits, [])

    def test_op_tag_replaces_only_translated(self):
        m = FakeMedia(title="流浪地球", tags={"genres": ["科幻", "Drama"]})
        trans = {"Drama": "剧情", "Sci-Fi": "科幻"}
        metadata = {"Genre": [{"tag": "Sci-Fi"}, {"tag": "Drama"}, {"tag": "Custom"}]}
        with mock.patch.object(mod, "fetch_metadata", return_value=metadata):
            changed = mod.op_tag(m, trans, set(trans), ["movie"], {"Genre": "genres"},
                                 "http://plex", "tok", mock.Mock())
        self.assertTrue(changed)
        self.assertEqual(m.edits, [
            ("tags", "genres", ["Sci-Fi", "Drama"], False, True),
            ("tags", "genres", ["科幻", "剧情"], True, False),
        ])
        self.assertEqual(m.reloads, 1)

    def test_op_tag_dedup_target(self):
        # 已有中文标签时只移除英文重复标签，不重复添加
        m = FakeMedia(title="x", tags={"genres": ["科幻", "Sci-Fi"]})
        trans = {"Sci-Fi": "科幻"}
        metadata = {"Genre": [{"tag": "Sci-Fi"}, {"tag": "科幻"}]}
        with mock.patch.object(mod, "fetch_metadata", return_value=metadata):
            mod.op_tag(m, trans, set(trans), ["movie"], {"Genre": "genres"},
                       "http://plex", "tok", mock.Mock())
        self.assertEqual(m.edits, [("tags", "genres", ["Sci-Fi"], True, True)])

    def test_op_tag_skip_collection_and_untranslated(self):
        m = FakeMedia(title="x", media_type="collection")
        with mock.patch.object(mod, "fetch_metadata") as fm:
            self.assertFalse(mod.op_tag(m, {"Action": "动作"}, {"Action"}, ["movie"],
                                        {"Genre": "genres"}, "http://plex", "tok", mock.Mock()))
            fm.assert_not_called()

    def test_op_tag_dry_run(self):
        m = FakeMedia(title="x")
        trans = {"Action": "动作"}
        metadata = {"Genre": [{"tag": "Action"}]}
        with mock.patch.object(mod, "fetch_metadata", return_value=metadata):
            self.assertTrue(mod.op_tag(m, trans, set(trans), ["movie"], {"Genre": "genres"},
                                       "http://plex", "tok", mock.Mock(), dry_run=True))
        self.assertEqual(m.edits, [])

    def test_op_tag_uses_object_tags_without_rest(self):
        # 对象自带标签属性时不应再发 REST 请求
        m = FakeMedia(title="x")
        m.genres = [SimpleNamespace(tag="Action"), SimpleNamespace(tag="Drama")]
        trans = {"Action": "动作", "Drama": "剧情"}
        with mock.patch.object(mod, "fetch_metadata") as fm:
            changed = mod.op_tag(m, trans, set(trans), ["movie"], {"Genre": "genres"},
                                 "http://plex", "tok", mock.Mock())
            fm.assert_not_called()
        self.assertTrue(changed)
        self.assertEqual(m.edits, [
            ("tags", "genres", ["Action", "Drama"], False, True),
            ("tags", "genres", ["动作", "剧情"], True, False),
        ])

    def test_op_tag_empty_object_tags_skips_rest(self):
        # 属性存在但为空列表：确实没有标签，不需要 REST 请求
        m = FakeMedia(title="x")
        m.genres = []
        with mock.patch.object(mod, "fetch_metadata") as fm:
            changed = mod.op_tag(m, {"Action": "动作"}, {"Action"}, ["movie"], {"Genre": "genres"},
                                 "http://plex", "tok", mock.Mock())
            fm.assert_not_called()
        self.assertFalse(changed)

    def test_op_tag_fallback_rest_when_attr_missing(self):
        m = FakeMedia(title="x")
        metadata = {"Genre": [{"tag": "Action"}]}
        with mock.patch.object(mod, "fetch_metadata", return_value=metadata) as fm:
            changed = mod.op_tag(m, {"Action": "动作"}, {"Action"}, ["movie"], {"Genre": "genres"},
                                 "http://plex", "tok", mock.Mock())
            fm.assert_called_once()
        self.assertTrue(changed)

    def test_get_obj_tags(self):
        self.assertIsNone(mod.get_obj_tags(FakeMedia(), "Genre", "genres"))
        m = FakeMedia()
        m.genres = [SimpleNamespace(tag="Action"), SimpleNamespace(tag=""), "Drama"]
        self.assertEqual(mod.get_obj_tags(m, "Genre", "genres"), ["Action", "Drama"])

    def test_get_obj_tags_from_xml(self):
        # Movie/Show 没有 styles/moods 属性时，从对象底层 XML 读取
        m = FakeMedia()
        m._data = ET.fromstring('<Video><Genre tag="Action"/><Style tag="Anime"/></Video>')
        self.assertEqual(mod.get_obj_tags(m, "Style", "styles"), ["Anime"])
        # 存在标签元素但缺少 Mood 元素：表示确实没有 Mood 标签，不应回退 REST
        self.assertEqual(mod.get_obj_tags(m, "Mood", "moods"), [])

    def test_get_obj_tags_no_tag_elements_returns_none(self):
        m = FakeMedia()
        m._data = ET.fromstring("<Video></Video>")
        self.assertIsNone(mod.get_obj_tags(m, "Genre", "genres"))

    def test_op_tag_movie_xml_styles_without_rest(self):
        # 影视媒体：genres 走属性、styles/moods 走 XML，全程不发 REST 请求
        m = FakeMedia(title="x")
        m.genres = [SimpleNamespace(tag="Action")]
        m._data = ET.fromstring('<Video><Genre tag="Action"/><Style tag="Anime"/><Mood tag="Dark"/></Video>')
        trans = {"Action": "动作", "Anime": "动画", "Dark": "黑暗"}
        allow = {"Genre": "genres", "Style": "styles", "Mood": "moods"}
        with mock.patch.object(mod, "fetch_metadata") as fm:
            changed = mod.op_tag(m, trans, set(trans), ["movie"], allow, "http://plex", "tok", mock.Mock())
            fm.assert_not_called()
        self.assertTrue(changed)
        tag_edits = [e for e in m.edits if e[0] == "tags"]
        self.assertIn(("tags", "genres", ["Action"], False, True), tag_edits)
        self.assertIn(("tags", "styles", ["Anime"], False, True), tag_edits)
        self.assertIn(("tags", "moods", ["Dark"], False, True), tag_edits)

    def test_unlock_tags(self):
        m = FakeMedia(title="x")
        mod.unlock_tags_for_media(m, ["movie"], {"Genre": "genres"})
        self.assertEqual(m.edits, [("tags", "genres", [], False, False)])


if __name__ == "__main__":
    unittest.main()

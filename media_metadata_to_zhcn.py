#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Plex 媒体元数据中文本地化（Media Metadata To ZHCN）

复刻自 sqkkyzx/my_script_for_plex 的 Media Metadata To ZHCN 功能，并做了以下优化：
  - 修复原版 `raise "字符串"` 在 Python 3 下抛 TypeError 的问题
  - 修复 argparse `type=bool` 导致 `--sortTitle false` 仍为 True 的问题
  - 命令行参数可覆盖配置文件（原版配置文件存在时完全忽略命令行参数）
  - 新增 --dry-run 预览模式，只打印将要做的修改
  - 新增 --unlock-tags，解锁标签锁定（原版函数定义了但从未调用）
  - 相对路径基于脚本所在目录解析，不再依赖启动时的工作目录
  - 复用 HTTP 会话 + 超时 + 自动重试，减少网络异常导致的失败
  - 单条媒体处理失败不再中断整个任务，结束时汇总失败列表
  - 标签翻译结果保序去重（原版用 set，顺序不稳定）
  - 已等于目标值的排序标题 / 已翻译的标签会跳过，重复运行幂等
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import sys
import time
from dataclasses import dataclass, field
from itertools import chain
from pathlib import Path

import pypinyin
import requests
import yaml
from plexapi.myplex import PlexServer
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

SCRIPT_DIR = Path(__file__).resolve().parent

# Plex 标签名 -> 对象属性名
TAG_FIELD_MAP = {
    "Genre": "genres",
    "Style": "styles",
    "Mood": "moods",
    "Country": "countries",
    "Director": "directors",
}

DEFAULT_ALLOW_LIBS = {
    "movie": ["movie", "collection"],
    "show": ["show"],
    "artist": ["artist", "album"],
}
DEFAULT_ALLOW_TAGS = {"Genre": "genres", "Style": "styles", "Mood": "moods"}

# 重新加载媒体对象时只取必要字段，避免拉取大量无关数据
PLEXAPI_RELOAD_OPTIONS = {
    "checkFiles": False,
    "includeAllConcerts": False,
    "includeBandwidths": False,
    "includeChapters": False,
    "includeChildren": False,
    "includeConcerts": False,
    "includeExternalMedia": False,
    "includeExtras": False,
    "includeFields": False,
    "includeGeolocation": False,
    "includeLoudnessRamps": False,
    "includeMarkers": False,
    "includeOnDeck": False,
    "includePopularLeaves": False,
    "includePreferences": False,
    "includeRelated": False,
    "includeRelatedCount": False,
    "includeReviews": False,
    "includeStations": False,
}


@dataclass
class Config:
    baseurl: str = ""
    token: str = ""
    days_ago: int = 0
    sort_title: bool = True
    trans_tags: bool = True
    tags_file: str = "tags.yaml"
    dry_run: bool = False
    unlock_tags: bool = False
    no_cache: bool = False
    verbose: bool = False


# ---------------------------------------------------------------------------
# 日志
# ---------------------------------------------------------------------------

def setup_logging(verbose: bool = False) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        force=True,
    )
    # 抑制 urllib3 的重试 WARNING，重试失败最终会以友好错误提示呈现
    logging.getLogger("urllib3").setLevel(logging.ERROR)


# ---------------------------------------------------------------------------
# 配置加载
# ---------------------------------------------------------------------------

def str2bool(value: str) -> bool:
    if isinstance(value, bool):
        return value
    v = str(value).strip().lower()
    if v in ("1", "true", "yes", "y", "on"):
        return True
    if v in ("0", "false", "no", "n", "off"):
        return False
    raise argparse.ArgumentTypeError(f"无法解析为布尔值：{value}")


def resolve_path(path_str: str) -> Path:
    """相对路径基于脚本所在目录解析；绝对路径原样返回。"""
    path = Path(path_str).expanduser()
    if not path.is_absolute():
        path = SCRIPT_DIR / path
    return path


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="将 Plex 媒体元数据本地化为中文（排序标题拼音首字母 + 标签汉化）。",
    )
    parser.add_argument("--configfile", default=None, help="配置文件路径（默认 config.yaml）")
    parser.add_argument("--baseurl", default=None, help="Plex 地址，例如 http://127.0.0.1:32400")
    parser.add_argument("--token", default=None, help="Plex Token")
    parser.add_argument("--daysAgo", "--days-ago", "--daysago", dest="daysAgo", type=int, default=None,
                        help="仅处理最近 N 天内新增的媒体，0 为不限制")
    parser.add_argument("--sortTitle", "--sort-title", "--sorttitle", dest="sortTitle", type=str2bool, default=None,
                        help="开启排序标题转拼音首字母（true/false）")
    parser.add_argument("--transTags", "--trans-tags", "--transtags", dest="transTags", type=str2bool, default=None,
                        help="开启标签翻译（true/false）")
    parser.add_argument("--tagsFile", "--tags-file", "--tagsfile", dest="tagsFile", default=None,
                        help="标签翻译字典路径，支持本地文件或 URL")
    parser.add_argument("--dry-run", action="store_true", help="预览模式：只打印将要做的修改，不写入 Plex")
    parser.add_argument("--unlock-tags", action="store_true", help="解锁指定标签，让 Plex 可重新刷新这些标签")
    parser.add_argument("--no-cache", action="store_true", help="忽略本地缓存，全量重新检查所有媒体")
    parser.add_argument("--verbose", "-v", action="store_true", help="输出调试日志")
    return parser.parse_args(argv)


def _load_yaml(path: Path) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f)
    if not isinstance(data, dict):
        raise ValueError(f"配置文件格式错误（应为键值映射）：{path}")
    return data


def load_config(argv: list[str] | None = None) -> tuple[Config, dict, dict]:
    """加载配置。

    优先级：命令行显式参数 > 配置文件 > 内置默认值。
    配置文件不存在时，必须通过命令行提供 baseurl 与 token。
    """
    args = parse_args(argv)

    cfg = Config()
    if args.configfile:
        config_path = Path(args.configfile).expanduser()
        if not config_path.is_absolute():
            config_path = SCRIPT_DIR / config_path
    else:
        config_path = SCRIPT_DIR / "config.yaml"

    raw: dict = {}
    if config_path.is_file():
        try:
            raw = _load_yaml(config_path)
        except Exception as exc:
            logging.warning("配置文件解析失败，忽略文件配置：%s", exc)
    elif args.configfile:
        logging.warning("指定的配置文件不存在：%s", config_path)

    auth = raw.get("auth") or {}
    cfg.baseurl = str(auth.get("baseurl") or raw.get("baseurl") or "")
    cfg.token = str(auth.get("token") or raw.get("token") or "")
    cfg.days_ago = int(raw.get("daysAgo", cfg.days_ago) or 0)
    if "sortTitle" in raw:
        cfg.sort_title = bool(raw["sortTitle"])
    if "transTags" in raw:
        cfg.trans_tags = bool(raw["transTags"])
    if raw.get("tagsFile"):
        cfg.tags_file = str(raw["tagsFile"])

    # 命令行显式参数覆盖配置文件
    if args.baseurl is not None:
        cfg.baseurl = args.baseurl
    if args.token is not None:
        cfg.token = args.token
    if args.daysAgo is not None:
        cfg.days_ago = args.daysAgo
    if args.sortTitle is not None:
        cfg.sort_title = args.sortTitle
    if args.transTags is not None:
        cfg.trans_tags = args.transTags
    if args.tagsFile is not None:
        cfg.tags_file = args.tagsFile
    cfg.dry_run = args.dry_run
    cfg.unlock_tags = args.unlock_tags
    cfg.no_cache = args.no_cache
    cfg.verbose = args.verbose

    # 允许库类型
    allow_libs: dict[str, list[str]] = DEFAULT_ALLOW_LIBS
    if isinstance(raw.get("allowLibs"), dict):
        try:
            parsed = {}
            for lib_type, items in raw["allowLibs"].items():
                enabled = [k for k, v in (items or {}).items() if v is True]
                if enabled:
                    parsed[lib_type] = enabled
            allow_libs = parsed or DEFAULT_ALLOW_LIBS
        except Exception as exc:
            logging.warning("allowLibs 解析失败，使用默认值：%s", exc)

    # 允许标签类型
    allow_tags: dict[str, str] = DEFAULT_ALLOW_TAGS
    if isinstance(raw.get("allowTags"), dict):
        parsed_tags = {
            tag: TAG_FIELD_MAP[tag]
            for tag, enabled in raw["allowTags"].items()
            if enabled and tag in TAG_FIELD_MAP
        }
        allow_tags = parsed_tags or DEFAULT_ALLOW_TAGS

    if not cfg.baseurl or not cfg.token:
        raise SystemExit(
            "缺少 Plex 连接信息：请编辑 config.yaml 填写 auth.baseurl 与 auth.token，"
            "或通过 --baseurl / --token 传入。"
        )

    return cfg, allow_libs, allow_tags


# ---------------------------------------------------------------------------
# 标签字典
# ---------------------------------------------------------------------------

def make_session() -> requests.Session:
    session = requests.Session()
    retry = Retry(
        total=2,
        backoff_factor=0.5,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=("GET", "PUT", "DELETE"),
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session


def load_tags(source: str, session: requests.Session | None = None) -> dict[str, str]:
    """加载标签翻译字典。source 可以是本地路径或 http(s) URL。"""
    session = session or make_session()
    if source.startswith(("http://", "https://")):
        response = session.get(source, timeout=20)
        response.raise_for_status()
        data = yaml.safe_load(response.text)
        logging.info("从 %s 读取标签翻译字典，共 %d 条", source, len(data or {}))
    else:
        path = resolve_path(source)
        if not path.is_file():
            raise SystemExit(f"标签字典文件不存在：{path}")
        data = _load_yaml(path)
        logging.info("从 %s 读取标签翻译字典，共 %d 条", path, len(data or {}))
    if not isinstance(data, dict):
        raise SystemExit("标签字典格式错误：应为“英文标签: 中文标签”的键值映射")
    return {str(k): str(v) for k, v in data.items()}


# ---------------------------------------------------------------------------
# 核心逻辑
# ---------------------------------------------------------------------------

def has_chinese(text: str | None) -> bool:
    """判断字符串是否包含中文。"""
    return any("\u4e00" <= ch <= "\u9fff" for ch in (text or ""))


def convert_sort_to_pinyin(text: str) -> str:
    """将标题转换为拼音首字母形式（英文/数字保留原样）。"""
    pinyin_list = pypinyin.pinyin(text, style=pypinyin.Style.FIRST_LETTER, errors="default")
    pinyin_str = "".join(item[0] for item in pinyin_list).upper()
    return pinyin_str.translate(str.maketrans("：（），、", ":(),,"))


def convert_tags_to_chinese(tags: list[str], transdict: dict[str, str]) -> list[str]:
    """翻译标签并保序去重。"""
    translated = [transdict.get(tag, tag) for tag in tags]
    return list(dict.fromkeys(translated))


def list_media(client: PlexServer, allow_libs: dict, days: int) -> list:
    filters = {"addedAt>>": f"{days}d"} if days else None
    medias = []
    seen: set[tuple] = set()
    for library in client.library.sections():
        for libtype in allow_libs.get(library.type, []):
            for media in library.search(libtype=libtype, filters=filters):
                key = (getattr(media, "key", None), getattr(media, "type", None))
                if key not in seen:
                    seen.add(key)
                    medias.append(media)
    return medias


def op_sort(media, dry_run: bool = False) -> bool:
    """设置中文标题的排序标题为拼音首字母。返回是否发生变更。"""
    title = getattr(media, "title", None) or ""
    if not has_chinese(title):
        return False
    new_sort_title = convert_sort_to_pinyin(title)
    if (getattr(media, "titleSort", None) or "") == new_sort_title:
        logging.debug("跳过 <%s>：排序标题已是 [%s]", title, new_sort_title)
        return False
    if dry_run:
        logging.info("[DRY-RUN] < %s > 排序标题 -> [%s]", title, new_sort_title)
        return True
    media.editField("titleSort", new_sort_title, locked=True)
    logging.info("设置 <%s> 排序标题 -> [%s]", title, new_sort_title)
    return True


def fetch_metadata(baseurl: str, token: str, media_key: str, session: requests.Session) -> dict:
    url = f"{baseurl.rstrip('/')}{media_key}"
    resp = session.get(
        url,
        headers={"X-Plex-Token": token, "Accept": "application/json"},
        timeout=15,
    )
    resp.raise_for_status()
    container = resp.json().get("MediaContainer", {}) or {}
    items = container.get("Metadata") or [{}]
    return items[0] or {}


TAG_ELEMENT_NAMES = ("Genre", "Style", "Mood", "Country", "Director")


def _tag_values(values: list) -> list[str]:
    result = []
    for item in values:
        tag = getattr(item, "tag", None)
        if tag is None and isinstance(item, str):
            tag = item
        if tag:
            result.append(tag)
    return result


def get_obj_tags(media, tag_name: str, tag_field: str) -> list[str] | None:
    """从媒体对象读取标签；返回 None 表示对象完全取不到，需要调用方回退 REST。

    1. plexapi 属性（genres/countries/directors/styles/moods）
    2. 对象底层 XML：plexapi 的 Movie/Show 没有 styles/moods 属性，但列表接口返回的
       XML 里带有 <Style>/<Mood> 元素，可直接读取，无需再发请求
    """
    try:
        values = getattr(media, tag_field)
    except AttributeError:
        values = None
    if isinstance(values, list):
        return _tag_values(values)
    data = getattr(media, "_data", None)
    if data is not None:
        try:
            # 只要 XML 里存在任意标签元素，就说明列表接口已返回标签信息，
            # 此时缺失的标签元素代表该媒体确实没有这类标签
            if any(data.find(name) is not None for name in TAG_ELEMENT_NAMES):
                return [el.get("tag") for el in data.findall(tag_name) if el.get("tag")]
        except Exception:
            pass
    return None


def collect_media_tags(media, allow_tags: dict[str, str], baseurl: str, token: str,
                       session: requests.Session) -> tuple[dict[str, list[str]], bool]:
    """读取媒体所有待处理的标签。返回 ({tag_name: [tags]}, 是否回退过 REST)。"""
    result: dict[str, list[str]] = {}
    metadata: dict | None = None
    used_rest = False
    for tag_name, tag_field in allow_tags.items():
        raw_tags = get_obj_tags(media, tag_name, tag_field)
        if raw_tags is None:
            used_rest = True
            if metadata is None:
                metadata = fetch_metadata(baseurl, token, media.key, session)
            raw_tags = [t.get("tag") for t in (metadata.get(tag_name) or []) if t.get("tag")]
        result[tag_name] = raw_tags
    return result, used_rest


def apply_tag_translations(media, tags_map: dict[str, list[str]], transdict: dict[str, str],
                           allow_tags: dict[str, str], dry_run: bool = False) -> bool:
    """按标签映射执行翻译。只替换“有中文译名且译名与原标签不同”的标签，其余保持原样。"""
    changed = False
    for tag_name, tag_field in allow_tags.items():
        raw_tags = tags_map.get(tag_name) or []
        if not raw_tags:
            continue
        to_remove = [t for t in raw_tags if t in transdict and transdict[t] != t]
        if not to_remove:
            continue
        # 目标中文标签去重，并跳过原标签里已存在的中文标签
        to_add = [t for t in dict.fromkeys(transdict[t] for t in to_remove) if t not in raw_tags]
        if dry_run:
            logging.info("[DRY-RUN] < %s > %s: 移除 %s，添加 %s", media.title, tag_name, to_remove, to_add)
            changed = True
            continue
        # 先移除旧英文标签（不锁定，同步本地对象），再写入中文标签并锁定
        media.editTags(tag_field, to_remove, not to_add, True).reload(**PLEXAPI_RELOAD_OPTIONS)
        if to_add:
            media.editTags(tag_field, to_add, True, False)
        logging.info("翻译 <%s> %s: %s -> %s", media.title, tag_name, to_remove, to_add or "（合并到已有标签）")
        changed = True
    return changed


def op_tag(media, transdict: dict[str, str], trans_tag_set: set[str], allow_types: list[str],
           allow_tags: dict[str, str], baseurl: str, token: str,
           session: requests.Session, dry_run: bool = False) -> bool:
    """翻译单个媒体的标签。返回是否发生变更（单媒体版本，不含缓存逻辑）。"""
    if getattr(media, "type", None) not in allow_types:
        return False
    tags_map, _ = collect_media_tags(media, allow_tags, baseurl, token, session)
    return apply_tag_translations(media, tags_map, transdict, allow_tags, dry_run)


CACHE_FILE = SCRIPT_DIR / ".cache.json"


def load_cache(path: Path) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_cache(path: Path, data: dict) -> None:
    tmp = path.with_name(path.name + ".tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception as exc:
        logging.debug("写入缓存失败：%s", exc)


def unlock_tags_for_media(media, allow_types: list[str], allow_tags: dict[str, str], dry_run: bool = False) -> None:
    """将指定标签字段重写为“当前标签 + 未锁定”，让 Plex 刷新元数据时能更新这些标签。"""
    if getattr(media, "type", None) not in allow_types:
        return
    for tag_name, tag_field in allow_tags.items():
        if dry_run:
            logging.info("[DRY-RUN] 解锁 <%s> %s", media.title, tag_name)
            continue
        media.editTags(tag_field, [], False, False).reload(**PLEXAPI_RELOAD_OPTIONS)
        logging.info("解锁 <%s> %s", media.title, tag_name)


def main(cfg: Config, allow_libs: dict, allow_tags: dict) -> int:
    session = make_session()
    try:
        client = PlexServer(cfg.baseurl.rstrip("/"), cfg.token, session=session, timeout=15)
        t1 = time.time()
        op_medias = list_media(client, allow_libs, cfg.days_ago)
        t2 = time.time()
    except Exception as exc:
        logging.debug("连接 Plex 失败", exc_info=True)
        raise SystemExit(
            f"连接 Plex 服务器或获取媒体列表失败，请检查 baseurl、token 以及服务器是否在线：{exc}"
        ) from exc
    logging.info("筛选到 %d 个媒体（daysAgo=%d），耗时 %.1fs", len(op_medias), cfg.days_ago, t2 - t1)

    allow_types = [item for item in chain.from_iterable(allow_libs.values()) if item != "collection"]
    failed: list[tuple[str, str]] = []

    if cfg.unlock_tags:
        for media in op_medias:
            try:
                unlock_tags_for_media(media, allow_types, allow_tags, cfg.dry_run)
            except Exception as exc:
                failed.append((getattr(media, "title", "?"), str(exc)))
        logging.info("标签解锁完成，耗时 %.1fs", time.time() - t2)

    t3 = time.time()
    if cfg.sort_title:
        for media in op_medias:
            try:
                op_sort(media, cfg.dry_run)
            except Exception as exc:
                failed.append((getattr(media, "title", "?"), str(exc)))
        logging.info("排序标题处理完成，耗时 %.1fs", time.time() - t3)

    t4 = time.time()
    if cfg.trans_tags:
        transdict = load_tags(cfg.tags_file, session)
        total_media = len(op_medias)
        tags_hash = hashlib.sha1(
            json.dumps(transdict, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        cache = {"tags_hash": tags_hash, "rest_checked": {}}
        if not cfg.no_cache:
            old = load_cache(CACHE_FILE)
            if old.get("tags_hash") == tags_hash and isinstance(old.get("rest_checked"), dict):
                cache = old
        rest_checked: dict = cache.setdefault("rest_checked", {})
        logging.info("开始标签翻译，共 %d 个媒体（字典 %d 条，缓存 %d 条）",
                     total_media, len(transdict), len(rest_checked))
        changed_count = skipped_count = rest_count = 0
        for idx, media in enumerate(op_medias, 1):
            cache_key = f"{getattr(media, 'type', '')}:{getattr(media, 'key', '')}"
            sig = f"{getattr(media, 'updatedAt', '')}|{tags_hash}"
            if getattr(media, "type", None) not in allow_types:
                skipped_count += 1
            elif not cfg.no_cache and not cfg.dry_run and rest_checked.get(cache_key) == sig:
                skipped_count += 1
            else:
                try:
                    tags_map, used_rest = collect_media_tags(media, allow_tags, cfg.baseurl, cfg.token, session)
                    if used_rest:
                        rest_count += 1
                    logging.debug("媒体 <%s> 原始标签：%s", getattr(media, "title", "?"), tags_map)
                    if apply_tag_translations(media, tags_map, transdict, allow_tags, cfg.dry_run):
                        changed_count += 1
                    if used_rest and not cfg.dry_run:
                        rest_checked[cache_key] = sig
                except Exception as exc:
                    failed.append((getattr(media, "title", "?"), str(exc)))
                    logging.debug("处理 <%s> 失败", getattr(media, "title", "?"), exc_info=True)
            if idx % 50 == 0 or idx == total_media:
                logging.info("标签翻译进度 %d/%d（已变更 %d，缓存跳过 %d，失败 %d）",
                             idx, total_media, changed_count, skipped_count, len(failed))
        if not cfg.no_cache and not cfg.dry_run:
            save_cache(CACHE_FILE, cache)
        logging.info("标签翻译完成，耗时 %.1fs，变更 %d 个，回退 REST %d 个",
                     time.time() - t4, changed_count, rest_count)
        if changed_count == 0 and rest_count == 0:
            logging.info("提示：未发现需要翻译的标签（标签可能已是中文，或字典中没有匹配的英文标签）；"
                         "可加 --verbose 查看各媒体原始标签")

    total = time.time() - t1
    if failed:
        logging.warning("共 %d 个媒体处理失败：", len(failed))
        for title, err in failed[:20]:
            logging.warning("  - %s: %s", title, err)
        if len(failed) > 20:
            logging.warning("  ... 其余 %d 条见 --verbose 日志", len(failed) - 20)
    logging.info("全部任务完成，总耗时 %.1fs%s", total, "（DRY-RUN，未写入 Plex）" if cfg.dry_run else "")
    return 1 if failed else 0


if __name__ == "__main__":
    config, allow_libs_, allow_tags_ = load_config()
    setup_logging(config.verbose)
    sys.exit(main(config, allow_libs_, allow_tags_))

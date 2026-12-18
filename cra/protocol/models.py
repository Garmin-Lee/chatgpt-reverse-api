"""网页版模型选择器的目录。

网页版现在从两份目录拼出模型选择器：
- /backend-api/tpp/models/（新目录）：工作模式的模型（GPT-6.3 Astra、GPT-6.2 Sol……），每个模型 5 档思考强度，
  `versions[].intelligence_presets` 是选择器滑杆上每一档的名字，`slider_settings` 是“默认”那条滑杆，
  `categories` 里有将要下线的日期；
- /backend-api/models（旧目录）：GPT-6、GPT-5.6 这类旧模型，每个版本一组“即时 / 中 / 高”。

这里整理成和网页一样的三部分：
- slider：“默认”滑杆的每一档（模型、档位、显示的名字）；
- models 里 legacy 为 False 的：每个系列（Astra、Sol、Terra、Luna）最新的一个，网页选择器的主列表；
- legacy 为 True 的：网页上“旧版模型”里的，retires 是下线日期。

每一项的 options 是它的滑杆：按顺序的（模型、档位、名字），选中一档就是用这个模型和档位。
"""

from __future__ import annotations

import re
from collections import Counter
from typing import Any

# 网页版的思考档位，从低到高；名字是选择器滑杆上显示的
EFFORTS = ("min", "standard", "extended", "xhigh", "max")
EFFORT_NAMES = {"min": "轻度", "standard": "中", "extended": "高", "xhigh": "极高", "max": "最高"}
# OpenAI 的 reasoning.effort 和以前用过的写法
ALIASES = {
    "none": "min", "minimal": "min", "low": "min", "light": "min", "min": "min",
    "medium": "standard", "standard": "standard",
    "high": "extended", "extended": "extended",
    "xhigh": "xhigh", "max": "max",
}
FAMILIES = ("Astra", "Sol", "Terra", "Luna")
LEGACY_PRIORITY = 50     # 旧目录里的模型没有 priority，排在同一版本号的新模型后面
_NAME = re.compile(r"^GPT-(\d+(?:\.\d+)*)(?:\s+(.+))?$")


def normalize_effort(value: Any) -> str:
    """换成网页版的档位名；认不出的返回空串（不指定档位，用模型自己的默认档）。"""
    return ALIASES.get(str(value or "").strip().lower(), "")


def rank(effort: str) -> int:
    return EFFORTS.index(effort) if effort in EFFORTS else len(EFFORTS)


def short_title(title: str) -> str:
    return title[4:] if title.startswith("GPT-") else title


def _version(title: str) -> tuple[tuple[int, ...], str]:
    """“GPT-6.2 Sol” → ((6, 2), "Sol")；没有版本号的返回 ((), "")。"""
    match = _NAME.match(title.strip())
    if not match:
        return (), ""
    return tuple(int(x) for x in match.group(1).split(".")), (match.group(2) or "").strip()


def _dicts(value: Any) -> list[dict[str, Any]]:
    return [x for x in value or [] if isinstance(x, dict)]


def _retiring(data: dict[str, Any]) -> dict[str, str]:
    """模型 → 下线日期（只认标了“即将下线”的分类）。"""
    out: dict[str, str] = {}
    for c in _dicts(data.get("categories")):
        if c.get("is_soft_deprecated") and c.get("hard_deprecation_date"):
            for slug in [c.get("default_model"), *(c.get("supported_models") or [])]:
                if slug:
                    out.setdefault(str(slug), str(c["hard_deprecation_date"])[:10])
    return out


def _updated(data: dict[str, Any]) -> dict[str, str]:
    """模型 → 分类的更新日期。网页的旧版模型里，同一版本号的按这个从早到晚排。"""
    out: dict[str, str] = {}
    for c in _dicts(data.get("categories")):
        for slug in [c.get("default_model"), *(c.get("supported_models") or [])]:
            if slug and c.get("date_updated"):
                out.setdefault(str(slug), str(c["date_updated"])[:10])
    return out


def _presets(version: dict[str, Any]) -> list[dict[str, Any]]:
    return [p for p in _dicts(version.get("intelligence_presets"))
            if p.get("preset_type", "available") == "available" and p.get("model_slug") and p.get("title")]


def _versions(data: dict[str, Any]) -> list[dict[str, Any]]:
    return [v for v in _dicts(data.get("versions")) if v.get("enabled", True)]


def _option(model: str, effort: str, label: str) -> dict[str, str]:
    return {"model": model, "effort": effort, "label": label}


def _entry(slug: str, title: str, short: str, options: list[dict[str, str]], *, legacy: bool,
           priority: float, retires: str = "", default_effort: str = "", updated: str = "") -> dict[str, Any]:
    efforts = [o["effort"] for o in options if o["model"] == slug and o["effort"]]
    return {
        "slug": slug, "title": title, "short": short or short_title(title),
        "efforts": efforts, "labels": {o["effort"]: o["label"] for o in options if o["model"] == slug and o["effort"]},
        "default_effort": default_effort if default_effort in efforts else "",
        "options": options, "legacy": legacy, "retires": retires, "priority": priority, "updated": updated,
    }


def _new_catalog(data: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, str] | None, list[dict[str, str]]]:
    retiring, updated = _retiring(data), _updated(data)
    names: dict[str, dict[str, str]] = {}
    shorts: dict[str, str] = {}
    for version in _versions(data):
        for preset in _presets(version):
            if preset.get("thinking_effort"):
                names.setdefault(str(preset["model_slug"]), {}).setdefault(str(preset["thinking_effort"]), str(preset["title"]))
        for slug in version.get("slugs") or []:
            shorts.setdefault(str(slug), str(version.get("short_display_text_for_intelligence") or ""))
    entries = []
    for model in _dicts(data.get("models")):
        slug = str(model.get("slug") or "")
        if not slug:
            continue
        levels = sorted({str(e["thinking_effort"]) for e in _dicts(model.get("thinking_efforts")) if e.get("thinking_effort")}, key=rank)
        short_labels = {str(e["thinking_effort"]): str(e.get("short_label") or "") for e in _dicts(model.get("thinking_efforts"))}
        label = lambda e: names.get(slug, {}).get(e) or EFFORT_NAMES.get(e) or short_labels.get(e) or e
        options = [_option(slug, e, label(e)) for e in levels] or [_option(slug, "", "默认")]
        priority = model.get("priority")
        entries.append(_entry(slug, str(model.get("title") or slug), shorts.get(slug, ""), options, legacy=True,
                              priority=priority if isinstance(priority, (int, float)) else LEGACY_PRIORITY - 1,
                              retires=retiring.get(slug, ""), default_effort=str(model.get("default_thinking_effort") or ""),
                              updated=updated.get(slug, "")))
    # 每个系列只有最新的一个在主列表里，其余都是旧版
    newest: dict[str, dict[str, Any]] = {}
    for entry in entries:
        number, family = _version(entry["title"])
        if family in FAMILIES and number:
            best = newest.get(family)
            if best is None or (number, -entry["priority"]) > (_version(best["title"])[0], -best["priority"]):
                newest[family] = entry
    for entry in newest.values():
        entry["legacy"] = False
    known = {e["slug"]: e for e in entries}
    default = None
    slug = str(data.get("default_model_slug") or "")
    if slug in known:
        default = {"model": slug, "effort": known[slug]["default_effort"]}
    slider = []
    for item in _dicts(data.get("slider_settings")):
        entry = known.get(str(item.get("model_slug") or ""))
        effort = str(item.get("thinking_effort") or "")
        if entry and (effort in entry["efforts"] or (not effort and not entry["efforts"])):
            slider.append(_option(entry["slug"], effort, entry["labels"].get(effort, "默认")))
    return entries, default, slider


def _old_catalog(data: dict[str, Any], *, all_versions: bool) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """旧目录的每个版本是一项（latest 除外，它的名字给“默认”滑杆用）。返回 (各项, latest 那一组预设)。"""
    retiring, updated = _retiring(data), _updated(data)
    entries, latest = [], []
    for version in _versions(data):
        presets = sorted(_presets(version), key=lambda p: p.get("id", 0))
        if not presets:
            continue
        if version.get("id") == "latest":
            latest = presets
            if not all_versions:
                continue
        options = [_option(str(p["model_slug"]), str(p.get("thinking_effort") or ""), str(p["title"])) for p in presets]
        thinking = next((o["model"] for o in options if o["effort"]), options[0]["model"])
        title = str(version.get("display_text_for_intelligence") or version.get("display_text") or thinking)
        short = str(version.get("short_display_text_for_intelligence") or "")
        retires = next((retiring[s] for s in [*(version.get("slugs") or []), *(o["model"] for o in options)] if s in retiring), "")
        entries.append(_entry(thinking, title, short if short != title else short_title(title), options,
                              legacy=not (all_versions and version.get("id") == "latest"),
                              priority=LEGACY_PRIORITY, retires=retires,
                              updated=next((updated[s] for s in [thinking, *(version.get("slugs") or [])] if s in updated), "")))
    return entries, latest


def build_catalog(new: dict[str, Any] | None, old: dict[str, Any] | None) -> dict[str, Any]:
    """一个账号的两份目录 → {"default", "slider", "models"}，排好顺序。"""
    entries: list[dict[str, Any]] = []
    default, slider, latest = None, [], []
    if new and _dicts(new.get("models")):
        entries, default, slider = _new_catalog(new)
    if old:
        olds, latest = _old_catalog(old, all_versions=not entries)
        have = {e["slug"] for e in entries}
        entries += [e for e in olds if e["slug"] not in have]
        if default is None and old.get("default_model_slug"):
            default = {"model": str(old["default_model_slug"]), "effort": ""}
        if not slider:
            slider = [_option(str(p["model_slug"]), str(p.get("thinking_effort") or ""), str(p["title"])) for p in latest]
            latest = []
    return {"default": default, "slider": label_slider(slider, latest, entries), "models": order(entries)}


def label_slider(slider: list[dict[str, str]], latest: list[dict[str, Any]],
                 entries: list[dict[str, Any]]) -> list[dict[str, str]]:
    """和网页一样给“默认”滑杆的每一档起名字：前几档沿用旧目录 latest 那一组的名字（即时 / 中 / 高），
    其余用自己模型的档位名；caption 是滑杆上方那一行的模型名。"""
    shorts = {e["slug"]: e["short"] for e in entries}
    out = [dict(o) for o in slider]
    lead = out[:len(latest)]
    if lead:
        common = Counter(o["model"] for o in lead).most_common(1)[0][0]
        for o, preset in zip(lead, latest):
            o["label"] = str(preset["title"])
            o["caption"] = shorts.get(common, short_title(common))
    for o in out[len(lead):]:
        o["caption"] = shorts.get(o["model"], short_title(o["model"]))
    return out


def _sort_key(entry: dict[str, Any]) -> tuple:
    number, _ = _version(entry["title"])
    if not entry["legacy"]:
        return (0, entry["priority"], ())
    padded = (tuple(number) + (0, 0, 0))[:3]      # “6” 和 “6.2” 比较时当成 6.0.0、6.2.0
    return (1, tuple(-x for x in padded) if number else (1, 0, 0), entry.get("updated") or "9999", entry["priority"], entry["title"])


def order(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """主列表按网页的优先级；旧版按版本号从新到旧，同一版本号的按分类的更新日期从早到晚。"""
    return sorted(entries, key=_sort_key)


def merge(catalogs: list[dict[str, Any]]) -> dict[str, Any]:
    """几个账号的目录合在一起：模型取并集（有一个账号放在主列表里就算主列表），默认和滑杆取第一个有的账号。"""
    models: dict[str, dict[str, Any]] = {}
    default, slider = None, []
    for catalog in catalogs:
        default = default or catalog.get("default")
        slider = slider or catalog.get("slider") or []
        for entry in catalog.get("models") or []:
            current = models.get(entry["slug"])
            if current is None:
                models[entry["slug"]] = {**entry, "options": [dict(o) for o in entry.get("options") or []],
                                         "efforts": list(entry.get("efforts") or []), "labels": dict(entry.get("labels") or {})}
                continue
            current["legacy"] = current["legacy"] and entry.get("legacy", True)
            current["priority"] = min(current["priority"], entry.get("priority", LEGACY_PRIORITY))
            current["retires"] = current["retires"] or entry.get("retires", "")
            for option in entry.get("options") or []:
                if not any(o["model"] == option["model"] and o["effort"] == option["effort"] for o in current["options"]):
                    current["options"].append(dict(option))
            current["options"].sort(key=lambda o: (o["model"] != current["slug"], rank(o["effort"])))
            for effort in entry.get("efforts") or []:
                if effort not in current["efforts"]:
                    current["efforts"].append(effort)
                    current["labels"].setdefault(effort, entry.get("labels", {}).get(effort, EFFORT_NAMES.get(effort, effort)))
            current["efforts"].sort(key=rank)
    return {"default": default, "slider": slider, "models": order(list(models.values()))}


def supports(catalog: dict[str, Any], model: str, effort: str) -> bool:
    """选择器里有没有这个（模型、档位）。"""
    for entry in catalog.get("models") or []:
        if any(o["model"] == model and o["effort"] == effort for o in entry.get("options") or []):
            return True
        if entry["slug"] == model and effort == "":
            return True
    return any(o["model"] == model and o["effort"] == effort for o in catalog.get("slider") or [])


def fit_effort(catalog: dict[str, Any], model: str, effort: str) -> str:
    """把档位调到这个模型有的档位上：没有这一档就用不超过它的最高一档，都比它高就用最低一档。
    目录里查不到这个模型（或者它没有档位可选，比如 auto）时原样返回。"""
    if not effort:
        return effort
    levels = sorted({o["effort"] for e in catalog.get("models") or [] for o in e.get("options") or []
                     if o["model"] == model and o["effort"]}, key=rank)
    if not levels or effort in levels:
        return effort
    lower = [e for e in levels if rank(e) <= rank(effort)]
    return lower[-1] if lower else levels[0]

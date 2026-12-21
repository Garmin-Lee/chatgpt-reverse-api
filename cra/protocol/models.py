"""网页版模型选择器的目录。

网页版的选择器只读一份目录：/backend-api/models?…&merged=true（新、旧模型合在一起的那份）。
- versions：选择器里的每一项，按网页的顺序。id 为 latest、is_model_range 为真的是“默认”，
  几个模型混在一条滑杆上；picker_group 为 older 的放在“旧版模型”里；
- versions[].intelligence_presets：这一项滑杆上的每一档（用哪个模型、哪个思考档位、显示的名字，
  selected_display_version / subtitle 是滑杆上方那一行写的模型名）；
- models：每个模型自己能用的思考档位；categories：将要下线的日期。

整理成 {"default", "slider", "models", "slugs"}：
- models：选择器里的每一项（slug 是这一项的编号，见 entry_id），options 是它的滑杆，按顺序的
  （模型、档位、名字、caption）；legacy 为真的是“旧版模型”，retires 是下线日期，range 为真的是“默认”；
- slider：“默认”那一项的滑杆；
- slugs：每个模型能用的思考档位（请求里直接写模型名时用来调档位）。

滑杆的每一档还带 tiers：除了标准以外还能选的速度（网页滑杆左上角的闪电就是“快速”，用量更高），
请求里写 service_tier（fast）就是打开它。

有的套餐（Go、免费）没有滑杆，输入框上只有一个“思考”开关：目录里这一项只有“即时”一档，
思考用的模型写在 categories 里（model_lane 以 thinking 开头的那一类）。这里把它接成第二档
（label“思考”，think 为真），请求里带了档位（不是最低档）就是打开思考。
"""

from __future__ import annotations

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
AUTO = "auto"     # “默认”那一项的编号：ChatGPT 收到 model=auto 时和网页“默认 · 即时”一样，由它自己挑（现在是 gpt-6-2）
# 速度档：网页版请求里的 service_tier；OpenAI 的 priority 当作快速
TIERS = {"fast": "fast", "priority": "fast", "ultrafast": "ultrafast"}


def normalize_tier(value: Any) -> str:
    """换成网页版的速度档；标准（standard / default / auto）和认不出的返回空串。"""
    return TIERS.get(str(value or "").strip().lower(), "")


def normalize_effort(value: Any) -> str:
    """换成网页版的档位名；认不出的返回空串（不指定档位，用模型自己的默认档）。"""
    return ALIASES.get(str(value or "").strip().lower(), "")


def rank(effort: str) -> int:
    return EFFORTS.index(effort) if effort in EFFORTS else len(EFFORTS)


def short_title(title: str) -> str:
    return title[4:] if title.startswith("GPT-") else title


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


def _slugs(data: dict[str, Any]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for model in _dicts(data.get("models")):
        if model.get("slug"):
            levels = {str(e.get("thinking_effort")) for e in _dicts(model.get("thinking_efforts")) if e.get("thinking_effort")}
            out[str(model["slug"])] = sorted(levels, key=rank)
    return out


def _thinking_models(data: dict[str, Any]) -> list[str]:
    """输入框上“思考”开关用的模型（categories 里 model_lane 以 thinking 开头的）。"""
    return [str(c["default_model"]) for c in _dicts(data.get("categories"))
            if str(c.get("model_lane") or "").startswith("thinking") and c.get("default_model")]


def plain(items: Any) -> dict[str, Any]:
    """只给了 slug、title、efforts 的简单列表（测试替身）补成目录。"""
    entries = []
    for item in _dicts(items):
        slug, title = str(item["slug"]), str(item.get("title") or item["slug"])
        efforts = list(item.get("efforts") or [])
        labels = {e: (item.get("labels") or {}).get(e) or EFFORT_NAMES.get(e, e) for e in efforts}
        short = short_title(title)
        options = [{"model": slug, "effort": e, "label": labels[e], "caption": short} for e in efforts] \
            or [{"model": slug, "effort": "", "label": "默认", "caption": short}]
        entries.append({"slug": slug, "title": title, "short": short, "efforts": efforts, "labels": labels,
                        "default_effort": "", "options": options, "legacy": bool(item.get("legacy")), "retires": "",
                        "priority": 0, "range": False})
    return {"default": None, "slider": [], "models": entries, "slugs": {e["slug"]: e["efforts"] for e in entries}}


def entry_id(version: dict[str, Any], options: list[dict[str, str]], taken: set[str]) -> str:
    """选择器一项的编号：“默认”是 auto；只有一个模型的就是这个模型；“即时 + 思考”那种（GPT-6.2 Sol、GPT-6）
    用即时那个模型（请求里只写它、不带档位就是即时，带档位就换成同一项里那一档的模型）。"""
    if version.get("is_model_range") or version.get("id") == "latest":
        base = AUTO
    else:
        base = options[0]["model"]
    return base if base not in taken else f"{base}@{version.get('id')}"


def _entry(slug: str, title: str, short: str, options: list[dict[str, str]], *, legacy: bool, priority: int,
           retires: str = "", range_: bool = False) -> dict[str, Any]:
    labels: dict[str, str] = {}
    for o in options:
        if o["effort"]:
            labels.setdefault(o["effort"], o["label"])
    return {"slug": slug, "title": title, "short": short or short_title(title), "efforts": list(labels), "labels": labels,
            "default_effort": "", "options": options, "legacy": legacy, "retires": retires, "priority": priority,
            "range": range_}


def build_catalog(data: dict[str, Any] | None) -> dict[str, Any]:
    """一个账号的目录 → {"default", "slider", "models", "slugs"}，顺序和网页一样。"""
    data = data if isinstance(data, dict) else {}
    retiring, slugs = _retiring(data), _slugs(data)
    thinking = _thinking_models(data)
    titles = {str(m["slug"]): str(m["title"]) for m in _dicts(data.get("models")) if m.get("slug") and m.get("title")}
    entries: list[dict[str, Any]] = []
    taken: set[str] = set()
    for version in _dicts(data.get("versions")):
        if not version.get("enabled", True):
            continue
        presets = sorted((p for p in _dicts(version.get("intelligence_presets"))
                          if p.get("preset_type", "available") == "available" and p.get("model_slug") and p.get("title")),
                         key=lambda p: p.get("id", 0) if isinstance(p.get("id"), int) else 0)
        if not presets:
            continue
        range_ = bool(version.get("is_model_range"))
        title = str(version.get("display_text_for_intelligence") or version.get("display_text_full") or version.get("display_text") or "")
        short = str(version.get("short_display_text_for_intelligence") or version.get("display_text") or short_title(title))
        options = [{"model": str(p["model_slug"]), "effort": str(p.get("thinking_effort") or ""), "label": str(p["title"]),
                    "caption": str(p.get("selected_display_version") or p.get("subtitle") or short),
                    "tiers": [{"id": str(t["service_tier"]), "name": str(t.get("title") or t["service_tier"]),
                               "description": str(t.get("subtitle") or "")}
                              for t in _dicts(p.get("service_tier_options")) if t.get("service_tier") and t["service_tier"] != "standard"]}
                   for p in presets]
        if not range_ and not any(o["effort"] or o["model"] in thinking for o in options):
            # 没有滑杆、只有“思考”开关的套餐：思考用的模型接成第二档
            extra = next((s for s in (str(s) for s in version.get("slugs") or []) if s in thinking), "")
            if extra:
                options.append({"model": extra, "effort": "", "label": "思考", "caption": options[0]["caption"], "tiers": [],
                                "think": True})
        if not any(c.isalpha() for c in title) and titles.get(options[0]["model"]):
            title = titles[options[0]["model"]]     # 这种套餐的目录里这一项只写了“6”，用模型自己的名字
            short = short_title(title) if any(c.isalpha() for c in short_title(title)) else title
            for o in options:
                o["caption"] = short
        slug = entry_id(version, options, taken)
        taken.add(slug)
        used = [*(o["model"] for o in options), *(str(s) for s in version.get("slugs") or [])]
        entries.append(_entry(slug, title or slug, short, options, legacy=version.get("picker_group") == "older",
                              priority=len(entries), retires=next((retiring[s] for s in used if s in retiring), ""),
                              range_=range_))
    if not entries:     # 没有选择器分组的账号：每个模型一项
        for model in _dicts(data.get("models")):
            slug = str(model.get("slug") or "")
            if not slug or slug in taken:
                continue
            taken.add(slug)
            levels = slugs.get(slug) or []
            title = str(model.get("title") or slug)
            options = [{"model": slug, "effort": e, "label": EFFORT_NAMES.get(e, e), "caption": short_title(title), "tiers": []}
                       for e in levels] or [{"model": slug, "effort": "", "label": "默认", "caption": short_title(title), "tiers": []}]
            entries.append(_entry(slug, title, short_title(title), options, legacy=False, priority=len(entries),
                                  retires=retiring.get(slug, "")))
    picker = next((e for e in entries if e["range"]), None)
    default = {"model": str(data["default_model_slug"]), "effort": ""} if data.get("default_model_slug") else None
    return {"default": default, "slider": [dict(o) for o in picker["options"]] if picker else [], "models": entries, "slugs": slugs}


def order(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """主列表在前、旧版在后，各自保持网页的顺序。"""
    return sorted(entries, key=lambda e: (bool(e.get("legacy")), e.get("priority", 0)))


def merge(catalogs: list[dict[str, Any]]) -> dict[str, Any]:
    """几个账号的目录合在一起：各项取并集（同一项以先出现的账号为准，有一个账号放在主列表里就算主列表）。"""
    models: dict[str, dict[str, Any]] = {}
    slugs: dict[str, list[str]] = {}
    default, slider = None, []
    for catalog in catalogs:
        default = default or catalog.get("default")
        slider = slider or catalog.get("slider") or []
        for slug, levels in (catalog.get("slugs") or {}).items():
            slugs[slug] = sorted(set(slugs.get(slug, [])) | set(levels), key=rank)
        for entry in catalog.get("models") or []:
            current = models.get(entry["slug"])
            if current is None:
                models[entry["slug"]] = {**entry, "priority": len(models), "options": [dict(o) for o in entry.get("options") or []]}
            else:
                current["legacy"] = current["legacy"] and entry.get("legacy", True)
                current["retires"] = current["retires"] or entry.get("retires", "")
    return {"default": default, "slider": slider, "models": order(list(models.values())), "slugs": slugs}


def _entry_of(catalog: dict[str, Any], model: str) -> dict[str, Any] | None:
    return next((e for e in catalog.get("models") or [] if e["slug"] == model), None)


def supports(catalog: dict[str, Any], model: str, effort: str) -> bool:
    """选择器里有没有这个（模型、档位）：某一项滑杆上的一档，或者某一项本身（不带档位 / 带它有的档位），
    或者目录里的模型和它自己能用的档位。"""
    for entry in catalog.get("models") or []:
        if any(o["model"] == model and o["effort"] == effort for o in entry.get("options") or []):
            return True
        if entry["slug"] == model and (effort == "" or effort in entry.get("efforts", [])):
            return True
    levels = (catalog.get("slugs") or {}).get(model)
    return levels is not None and (effort == "" or effort in levels)


def _fit(levels: list[str], effort: str) -> str:
    if not levels or effort in levels:
        return effort
    lower = [e for e in levels if rank(e) <= rank(effort)]
    return lower[-1] if lower else levels[0]


def fit_effort(catalog: dict[str, Any], model: str, effort: str) -> str:
    """把档位调到这个模型有的档位上：没有这一档就用不超过它的最高一档，都比它高就用最低一档。
    目录里查不到这个模型（或者它没有档位可选，比如 auto）时原样返回。"""
    if not effort:
        return effort
    levels = (catalog.get("slugs") or {}).get(model) or sorted({o["effort"] for e in catalog.get("models") or []
                                                                for o in e.get("options") or [] if o["model"] == model and o["effort"]}, key=rank)
    return _fit(levels, effort)


def resolve(catalog: dict[str, Any], model: str, effort: str) -> tuple[str, str]:
    """请求里的（模型、档位）→ 真正发给网页版的。写的是选择器一项的编号并带了档位时，换成这一项滑杆上那一档的模型
    （比如 gpt-6-2-instant + extended → gpt-6-2-thinking-wm 的 extended；auto + min → gpt-6.3-astra-wm 的 min），
    没有这一档就用不超过它的最高一档；只有“思考”开关的一项带了档位就换成思考的模型；
    其余的只把档位调到这个模型有的档位上。"""
    entry = _entry_of(catalog, model)
    if entry and effort and entry.get("efforts"):
        level = _fit(sorted(entry["efforts"], key=rank), effort)
        hit = next((o for o in entry["options"] if o["effort"] == level), None)
        if hit:
            return hit["model"], hit["effort"]
    switch = next((o for e in catalog.get("models") or [] for o in e.get("options") or [] if o.get("think")
                   and (e is entry or o["model"] == model)), None)
    if switch and effort:      # 只有“思考”开关的一项：带了档位就是开思考（最低档是不开），思考的模型自己没有档位
        if switch["model"] == model or rank(effort) > 0:
            return switch["model"], ""
        return entry["options"][0]["model"], ""
    return model, fit_effort(catalog, model, effort)


def fit_tier(catalog: dict[str, Any], model: str, effort: str, tier: str) -> str:
    """速度档只在这一档支持时才用（目录里查不到这个模型时原样返回）。"""
    tier = normalize_tier(tier)
    if not tier:
        return ""
    found = [o for e in catalog.get("models") or [] for o in e.get("options") or [] if o["model"] == model and o["effort"] == effort]
    if not found and model not in (catalog.get("slugs") or {}):
        return tier
    return tier if any(t.get("id") == tier for o in found for t in o.get("tiers") or []) else ""

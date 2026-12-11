"""Evidence-backed automatic tags and bilingual topic aliases for the archive."""

import re

from personal_agent.archive.models import key

# Labels describe the subject of a segment. Cues must appear in the evidence,
# while query aliases may deliberately be broader than those words.
TOPICS = {
    "visual-arts": (
        "视觉艺术",
        ("art", "artwork", "美术", "绘画"),
        (
            "watercolor",
            "sketching",
            "oil painting",
            "printmaking",
            "linocut",
            "line cut",
            "line-cut",
            "水彩",
            "素描",
            "版画",
            "石版画",
            "油画",
        ),
    ),
    "film": (
        "电影与放映",
        ("screen culture", "cinema", "电影", "放映"),
        (
            "silent film",
            "film screening",
            "documentary screening",
            "movie screening",
            "放映",
            "纪录片",
            "默片",
        ),
    ),
    "nature": (
        "自然观测",
        ("environment", "ecology", "生态", "自然"),
        (
            "tide sampling",
            "birdwatching",
            "bird count",
            "water sampling",
            "wetland survey",
            "潮汐观测",
            "观鸟",
            "鸟类调查",
            "水样",
            "湿地调查",
        ),
    ),
    "repair": (
        "维修",
        ("fixing things", "maintenance", "检修", "修理"),
        (
            "repair clinic",
            "soldering",
            "socket wrench",
            "repair workshop",
            "维修",
            "焊接",
            "套筒扳手",
            "故障排除",
        ),
    ),
    "food": (
        "饮食与烹饪",
        ("cuisine", "food preparation", "美食", "烹饪"),
        (
            "cooking class",
            "bread making",
            "bread-making",
            "sourdough",
            "recipe",
            "food tasting",
            "食谱",
            "烘焙",
            "做饭",
            "品鉴",
        ),
    ),
    "reading": (
        "阅读",
        ("literature", "书籍", "读书"),
        ("book club", "reading group", "novel discussion", "读书会", "共读", "书评"),
    ),
    "travel": (
        "旅行",
        ("tourism", "出游", "旅游"),
        ("boarding pass", "hotel booking", "road trip", "登机牌", "住宿预订", "自驾游"),
    ),
    "fitness": (
        "运动健身",
        ("physical activity", "体育", "锻炼"),
        ("running club", "swim practice", "strength training", "跑团", "游泳训练", "力量训练"),
    ),
    "study": (
        "学习",
        ("education", "coursework", "课程", "学习"),
        ("lecture notes", "exam review", "study group", "课堂笔记", "考试复习", "学习小组"),
    ),
}

_NAME_TO_TOPIC = {
    key(name): topic
    for topic, (label, aliases, _) in TOPICS.items()
    for name in (topic, label, *aliases)
}


def _phrase_pattern(phrases: tuple[str, ...]) -> re.Pattern[str]:
    return re.compile(
        "|".join(
            "(?<![a-z0-9])" + re.escape(phrase) + "(?![a-z0-9])"
            if phrase.isascii()
            else re.escape(phrase)
            for phrase in sorted(phrases, key=len, reverse=True)
        ),
        re.IGNORECASE,
    )


_PATTERNS = {topic: _phrase_pattern(cues) for topic, (_, _, cues) in TOPICS.items()}
_QUESTION_PATTERNS = {
    topic: _phrase_pattern(tuple(map(key, (topic, label, *aliases))))
    for topic, (label, aliases, _) in TOPICS.items()
}


def resolve_topic(value: str) -> str | None:
    return _NAME_TO_TOPIC.get(key(value))


def topic_in_question(question: str) -> str | None:
    """Use a known topic only when the question has one unambiguous theme."""
    normalized = key(question)
    matches = [topic for topic, pattern in _QUESTION_PATTERNS.items() if pattern.search(normalized)]
    return matches[0] if len(matches) == 1 else None


def tags_in(text: str) -> list[tuple[str, str]]:
    """One exact supporting quote per detected topic in a source segment."""
    return [
        (topic, match[0])
        for topic, pattern in _PATTERNS.items()
        if (match := pattern.search(text)) is not None
    ]

"""netkeibaのレース見出しにある馬場状態を読み取る。"""

import re
import unicodedata

TRACK_CONDITION_NAMES = {
    "良": "良",
    "稍": "稍重",
    "稍重": "稍重",
    "重": "重",
    "不": "不良",
    "不良": "不良",
}

RACE_HEADERS = ":is(.RaceData01, .Race_Data, .RaceData)"
TRACK_CONDITION_FIELDS = f"{RACE_HEADERS} :is(.Item03, .Item04)"


def extract_track_condition_field(soup):
    """専用欄の値を返す。値が取れなければNone、値が競合すれば空文字。"""
    conditions = {
        TRACK_CONDITION_NAMES.get(element.get_text(strip=True), "")
        for element in soup.select(TRACK_CONDITION_FIELDS)
    }
    conditions.discard("")
    if not conditions:
        return None
    return conditions.pop() if len(conditions) == 1 else ""


def extract_turf_course(soup, distance):
    """同距離の芝見出しから使用コースのA〜Dを取得する。"""
    if not isinstance(distance, int) or distance <= 0:
        return ""
    pattern = re.compile(
        rf"芝\s*{distance}\s*m\s*[/（(]?\s*"
        r"(?:右|左|直線|直)\s*(?:内|外)?\s*"
        r"([A-D])(?=$|[\s/|(),、])"
    )
    courses = set()
    for header in soup.select(RACE_HEADERS):
        header_text = unicodedata.normalize("NFKC", header.get_text(" ", strip=True))
        courses.update(pattern.findall(header_text))
    return courses.pop() if len(courses) == 1 else ""

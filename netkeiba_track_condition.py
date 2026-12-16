"""netkeibaのレース見出しにある馬場状態を読み取る。"""

TRACK_CONDITION_NAMES = {
    "良": "良",
    "稍": "稍重",
    "稍重": "稍重",
    "重": "重",
    "不": "不良",
    "不良": "不良",
}

TRACK_CONDITION_FIELDS = (
    ":is(.RaceData01, .Race_Data, .RaceData) :is(.Item03, .Item04)"
)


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

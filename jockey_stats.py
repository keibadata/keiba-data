"""騎手の過去成績と当日の確定成績を表示用にまとめる。"""

import argparse
import json
import os
import re
import time
import unicodedata
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time as clock_time, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlsplit

import requests
from bs4 import BeautifulSoup

JST = timezone(timedelta(hours=9))
RACE_BASE = "https://race.netkeiba.com/race/"
HISTORY_BASE = "https://www.keibalab.jp/db/jockey/"
CACHE_DIRECTORY = Path(".jockey-stats-cache")
STATS_FILE = Path("jockey_stats.json")
HISTORY_RIDES = 60
HISTORY_DAYS = 365
HISTORY_PAGES = 8
HISTORY_SECONDS = 14
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ja,en;q=0.8",
}
NETKEIBA_RACE_HOSTS = {"race.netkeiba.com", "race.sp.netkeiba.com"}
NETKEIBA_JOCKEY_HOSTS = {"db.netkeiba.com", "db.sp.netkeiba.com"}
NON_STARTS = {"取", "取消", "出走取消", "除", "除外", "競走除外", "発走除外"}
STARTED_WITHOUT_PLACE = {"中", "中止", "競走中止", "失", "失格"}
REASON_PREFIXES = ("騎手・過去｜", "騎手・当日｜")
RACE_ID = re.compile(r"(?:19|20)[0-9]{2}(?:0[1-9]|10)[0-9]{4}(?:0[1-9]|1[0-2])")


def read_json(path):
    try:
        with Path(path).open(encoding="utf-8") as file:
            data = json.load(file)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_json(path, data):
    path = Path(path)
    temporary = path.with_suffix(f".{os.getpid()}.tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def normalized(value):
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", str(value or ""))).strip()


def text(element):
    return normalized(element.get_text("", strip=True)) if element else ""


def request_page(url, timeout=(3, 4)):
    response = requests.get(url, headers=HEADERS, timeout=timeout)
    response.raise_for_status()
    if not response.encoding or response.encoding.lower() in {"ascii", "iso-8859-1"}:
        response.encoding = response.apparent_encoding
    return BeautifulSoup(response.text, "html.parser"), response.url


def race_page(page, race_id):
    url = f"{RACE_BASE}{page}.html?race_id={race_id}"
    soup, final_url = request_page(url)
    parsed = urlsplit(final_url)
    if (
        parsed.hostname not in NETKEIBA_RACE_HOSTS
        or parse_qs(parsed.query).get("race_id") != [race_id]
    ):
        raise ValueError("レースページのID不一致")
    return soup


def find_jockey_id(row):
    ids = set()
    for link in row.select("a[href*='/jockey/']"):
        parsed = urlsplit(link.get("href", ""))
        match = re.fullmatch(r"/jockey/(?:result/(?:recent/)?)?([0-9]{5})/?", parsed.path)
        if match and (not parsed.netloc or parsed.hostname in NETKEIBA_JOCKEY_HOSTS):
            ids.add(match[1])
    return ids.pop() if len(ids) == 1 else ""


def find_horse_id(row):
    ids = {
        match[1]
        for link in row.select("a[href*='/horse/']")
        if (match := re.search(r"/horse/([0-9]{10})(?:/|$)", urlsplit(link.get("href", "")).path))
    }
    return ids.pop() if len(ids) == 1 else ""


def jockey_name(value):
    value = re.sub(r"[★☆△▲◇◆]", "", normalized(value))
    return re.sub(r"\s+[0-9]{2}(?:\.[0-9])?$", "", value).replace(" ", "")


def card_jockeys(soup):
    mapping = {}
    conflicts = set()
    for row in soup.select("tr.HorseList") or soup.select(".HorseList"):
        horse = find_horse_id(row)
        rider = find_jockey_id(row)
        if not horse or not rider:
            continue
        name = jockey_name(text(row.select_one("a[href*='/jockey/']")))
        identity = (rider, name)
        if horse in mapping and mapping[horse] != identity:
            conflicts.add(horse)
        mapping[horse] = identity
    return {horse: identity for horse, identity in mapping.items() if horse not in conflicts}


def start_time(soup, race_date):
    declared = os.environ.get("DAILY_START_AT", "").strip()
    if declared:
        try:
            parsed = datetime.fromisoformat(declared)
        except ValueError:
            return None
        if parsed.tzinfo is not None and parsed.astimezone(JST).date() == race_date:
            return parsed.astimezone(JST)
        return None

    header = soup.select_one(".RaceData01, .Race_Data, .RaceData")
    match = re.match(r"^(\d{1,2}):(\d{2})(?:発走|\s|/|$)", normalized(header.get_text(" ", strip=True))) if header else None
    if not match:
        return None
    try:
        return datetime.combine(race_date, clock_time(int(match[1]), int(match[2])), tzinfo=JST)
    except ValueError:
        return None


def finish_status(value):
    value = normalized(value).replace(" ", "")
    if value in NON_STARTS:
        return "did_not_start", None
    if value in STARTED_WITHOUT_PLACE:
        return "started", None
    match = re.fullmatch(r"([1-9][0-9]*)(?:着|降)?", value)
    return ("started", int(match[1])) if match else ("unknown", None)


def confirmed_rides(race_id, cutoff):
    if datetime.now(JST) >= cutoff:
        return None
    try:
        soup = race_page("result", race_id)
    except (requests.RequestException, ValueError) as exc:
        print(f"jockey result {race_id}: {exc}")
        return None
    if datetime.now(JST) >= cutoff:
        return None

    payout_confirmed = any(
        text(cell) == "単勝" and re.search(r"[0-9,]+\s*円", row.get_text(" ", strip=True))
        for row in soup.select("table tr") for cell in row.find_all(["td", "th"], recursive=False)
    )
    table = soup.select_one("table.ResultRefund, table.RaceTable01")
    if not payout_confirmed or not table:
        return None

    result_card = None
    if not table.select_one("a[href*='/jockey/']"):
        try:
            result_card = card_jockeys(race_page("shutuba", race_id))
        except (requests.RequestException, ValueError) as exc:
            print(f"jockey result card {race_id}: {exc}")
            return None
    if datetime.now(JST) >= cutoff:
        return None

    rides = {}
    invalid = False
    for row in table.select("tr"):
        cells = row.find_all("td", recursive=False)
        if len(cells) < 4:
            continue
        status, place = finish_status(text(cells[0]))
        if status == "did_not_start":
            continue
        jockey = find_jockey_id(row)
        if not jockey and result_card is not None:
            # スマホ版は騎手IDを持たない。結果の馬IDと騎手表記を出馬表と照合する。
            detail = row.select_one(".Detail_Right")
            result_name = jockey_name(detail.get_text("\n", strip=True).split("\n", 1)[0]) if detail else ""
            card_rider, card_name = result_card.get(find_horse_id(row), ("", ""))
            if result_name and result_name == card_name:
                jockey = card_rider
        if status != "started" or not jockey or jockey in rides:
            invalid = True
            continue
        rides[jockey] = place
    return (rides, not invalid) if rides else None


def counts(places):
    return {
        "rides": len(places),
        "wins": sum(place == 1 for place in places),
        "top3": sum(place is not None and 1 <= place <= 3 for place in places),
    }


def today_results(race_id, race_date, cutoff):
    race_number = int(race_id[-2:])
    if datetime.now(JST).date() != race_date:
        return {"status": "no_race_day_snapshot"}
    if cutoff is None:
        return {"status": "start_time_unknown"}
    if datetime.now(JST) >= cutoff:
        return {"status": "past_start"}
    if race_number == 1:
        return {"status": "no_previous_races", "confirmed_races": []}

    previous = read_json("day_races.json")
    valid = previous.get("race_id") == race_id and previous.get("future_race_usage") is False
    if not valid:
        return {"status": "results_unavailable"}

    race_ids = sorted({
        item["race_id"] for item in (previous.get("collected_races") or [])
        if isinstance(item, dict) and item.get("finished") is True
        and RACE_ID.fullmatch(str(item.get("race_id", "")))
        and item["race_id"][:-2] == race_id[:-2]
        and int(item["race_id"][-2:]) < race_number
    })
    with ThreadPoolExecutor(max_workers=4) as executor:
        results = list(executor.map(lambda earlier: confirmed_rides(earlier, cutoff), race_ids))

    confirmed = [int(earlier[-2:]) for earlier, result in zip(race_ids, results) if result is not None]
    valid_rides = [result[0] for result in results if result is not None]
    riders = {jockey for race in valid_rides for jockey in race}
    errors = previous.get("errors") or any(result is None or not result[1] for result in results)
    return {
        "status": "partial" if errors else "ok" if confirmed else "no_confirmed_races",
        "confirmed_races": confirmed,
        "unconfirmed_races": race_number - 1 - len(confirmed),
        "captured_at": datetime.now(JST).isoformat(timespec="seconds"),
        "riders": {
            jockey: counts([rides[jockey] for rides in valid_rides if jockey in rides])
            for jockey in riders
        },
    }


def read_history_page(url, jockey, year, deadline):
    available = deadline - time.monotonic()
    if available <= 0:
        raise TimeoutError("過去成績の取得時間切れ")
    soup, final_url = request_page(url, timeout=(min(2, available), min(3, available)))
    parsed = urlsplit(final_url)
    expected_path = f"/db/jockey/{jockey}/history.html"
    query = parse_qs(parsed.query)
    if parsed.hostname not in {"www.keibalab.jp", "keibalab.jp"} or parsed.path != expected_path:
        raise ValueError("騎手履歴ページのID不一致")
    if query.get("year") != [str(year)]:
        raise ValueError("騎手履歴ページの年度不一致")

    for table in soup.select("table.tables"):
        headings = [text(cell) for cell in table.select("thead th")]
        required = ("日付", "開催", "コース", "R", "着")
        if not all(key in headings for key in required):
            continue
        indices = {key: headings.index(key) for key in required}
        rows = []
        for row in table.select("tbody tr"):
            cells = row.find_all("td", recursive=False)
            if len(cells) <= max(indices.values()):
                continue
            fields = {key: text(cells[index]) for key, index in indices.items()}
            raced_on = date.fromisoformat(fields["日付"].replace("/", "-"))
            if raced_on.year != year:
                raise ValueError("騎乗履歴に別年度の結果が混在")
            status, place = finish_status(fields["着"])
            if status == "unknown":
                raise ValueError(f"騎乗履歴の着順が不明: {fields['着']}")
            if status == "started":
                rows.append((raced_on, fields["開催"], fields["コース"], fields["R"], place))
        next_link = next(
            (link for link in soup.select("a[href]") if text(link).upper().startswith("NEXT")),
            None,
        )
        next_url = urljoin(final_url, next_link["href"]) if next_link else ""
        if next_url:
            next_location = urlsplit(next_url)
            next_query = parse_qs(next_location.query)
            if (
                next_location.hostname != parsed.hostname
                or next_location.path != expected_path
                or next_query.get("year") != [str(year)]
                or int(next_query["page"][0]) != int(query.get("page", ["1"])[0]) + 1
            ):
                raise ValueError("騎乗履歴のページ番号が不連続")
        return rows, next_url

    year_total = next(
        ([text(cell) for cell in row.find_all(["th", "td"], recursive=False)]
         for row in soup.select("table.tables tbody tr") if text(row.find(["th", "td"])) == str(year)),
        [],
    )
    if year_total and len(year_total) > 15 and year_total[15] in {"0", "-"}:
        return [], ""
    raise ValueError("騎乗履歴の表を取得できない")


def past_rides(jockey, race_date, deadline):
    cache_path = CACHE_DIRECTORY / f"{race_date.isoformat()}-{jockey}.json"
    cached = read_json(cache_path)
    if cached.get("complete") is True:
        return cached

    first_day = race_date - timedelta(days=HISTORY_DAYS)
    sampled = {}
    oldest = race_date
    pages = 0
    try:
        for year in range(race_date.year, first_day.year - 1, -1):
            url = f"{HISTORY_BASE}{jockey}/history.html?year={year}"
            while url:
                if pages >= HISTORY_PAGES:
                    raise TimeoutError("騎乗履歴の取得上限に到達")
                rows, url = read_history_page(url, jockey, year, deadline)
                pages += 1
                for raced_on, venue, course, number, place in rows:
                    if raced_on > oldest and raced_on < race_date:
                        raise ValueError("騎乗履歴が日付順に並んでいない")
                    if raced_on < first_day:
                        break
                    if raced_on >= race_date:
                        continue
                    sampled[(raced_on.isoformat(), venue, course, number)] = place
                    oldest = raced_on
                    if len(sampled) == HISTORY_RIDES:
                        break
                else:
                    continue
                break
            if len(sampled) == HISTORY_RIDES or (rows and rows[-1][0] < first_day):
                break
        complete = True
    except (requests.RequestException, ValueError, TimeoutError, KeyError, IndexError) as exc:
        print(f"jockey past {jockey}: {exc}")
        complete = False

    result = {"complete": complete, "sample": [[*key, value] for key, value in sampled.items()]}
    if complete:
        CACHE_DIRECTORY.mkdir(exist_ok=True)
        write_json(cache_path, result)
    return result


def historical_stats(record, venue, surface, distance):
    course = {"芝": "芝", "ダート": "ダ"}.get(surface)
    if not course or not re.fullmatch(r"[0-9]{3,4}", str(distance)) or not venue:
        return {"status": "course_unknown"}
    match_venue = re.compile(rf"[0-9]+回{re.escape(venue)}[0-9]+日")
    sample = record.get("sample", [])
    if not sample and not record["complete"]:
        return {"status": "unavailable"}
    matches = [
        place for _, meeting, row_course, _, place in sample
        if match_venue.fullmatch(meeting) and row_course == f"{course}{distance}"
    ]
    result = counts(matches)
    result["status"] = "ok" if record["complete"] else "partial"
    result["sample_rides"] = len(sample)
    result["win_rate"] = round(100 * result["wins"] / result["rides"], 1) if result["rides"] else None
    result["top3_rate"] = round(100 * result["top3"] / result["rides"], 1) if result["rides"] else None
    return result


def collect():
    race = read_json("race.json")
    race_id = str(race.get("race_id", ""))
    if not RACE_ID.fullmatch(race_id) or race_id != os.environ.get("RACE_ID", race_id):
        raise ValueError("対象の中央レースIDを照合できない")
    race_date = date.fromisoformat(race["race_date"])
    result = {"race_id": race_id, "riders": {}, "today": {"status": "results_unavailable"}, "past": {}}
    write_json(STATS_FILE, result)

    try:
        soup = race_page("shutuba", race_id)
    except (requests.RequestException, ValueError) as exc:
        print(f"jockey card {race_id}: {exc}")
        return
    horse_ids = {str(horse["horse_id"]) for horse in race.get("horses", []) if horse.get("horse_id")}
    result["riders"] = {
        horse: identity[0] for horse, identity in card_jockeys(soup).items() if horse in horse_ids
    }
    result["today"] = today_results(race_id, race_date, start_time(soup, race_date))
    write_json(STATS_FILE, result)

    unique = sorted(set(result["riders"].values()))
    if unique:
        deadline = time.monotonic() + HISTORY_SECONDS
        with ThreadPoolExecutor(max_workers=4) as executor:
            histories = executor.map(lambda jockey: past_rides(jockey, race_date, deadline), unique)
            result["past"] = {
                jockey: historical_stats(history, race.get("track"), race.get("surface"), race.get("distance"))
                for jockey, history in zip(unique, histories)
            }
    write_json(STATS_FILE, result)
    print(
        "jockey stats:",
        "riders", len(result["riders"]),
        "today", result["today"]["status"],
        "past", dict(Counter(item["status"] for item in result["past"].values())),
    )


def past_label(past):
    prefix = "騎手・過去｜同条件"
    if past.get("status") not in {"ok", "partial"}:
        return f"{prefix} 取得不明"
    label = f"{prefix} {past['rides']}鞍"
    if past["rides"]:
        label += f"・勝率{past['win_rate']:.1f}%・3着内率{past['top3_rate']:.1f}%"
    label += f"（過去365日・直近{past['sample_rides']}鞍から"
    return label + ("・一部取得）" if past["status"] == "partial" else "）")


def today_label(today, rider):
    prefix = "騎手・当日｜同競馬場"
    if not rider:
        return f"{prefix} 取得不明"
    status = today.get("status")
    if status in {"no_previous_races", "no_confirmed_races"}:
        return f"{prefix} 確定結果なし"
    if status == "no_race_day_snapshot":
        return f"{prefix} 開催当日の集計なし"
    if status in {"past_start", "start_time_unknown"}:
        return f"{prefix} 発走前の集計なし"
    race_count = len(today.get("confirmed_races", []))
    if not race_count:
        return f"{prefix} 取得不明"
    rides = today["riders"].get(rider, counts([]))
    partial = "・一部取得" if status == "partial" else ""
    return (
        f"{prefix} {rides['rides']}鞍・{rides['wins']}勝・3着内{rides['top3']}回"
        f"（確定{race_count}Rを集計{partial}）"
    )


def attach():
    race = read_json("race.json")
    analysis = read_json("final_analysis.json")
    stats = read_json(STATS_FILE)
    race_id = race.get("race_id")
    if not race_id or race_id != analysis.get("race_id") or race_id != stats.get("race_id"):
        print("騎手成績の対象レースIDを照合できないため表示を保留")
        return
    today = stats.get("today", {})
    for horse in analysis.get("ranking", []):
        rider = stats.get("riders", {}).get(str(horse.get("horse_id")))
        past = stats.get("past", {}).get(rider, {})
        horse_today = {
            key: today[key] for key in ("status", "confirmed_races", "unconfirmed_races", "captured_at")
            if key in today
        }
        if rider and today.get("confirmed_races"):
            horse_today.update(today["riders"].get(rider, counts([])))
        horse["jockey_stats"] = {"past": past, "today": horse_today}
        reasons = [
            reason for reason in horse.get("reasons", [])
            if not (isinstance(reason, str) and reason.startswith(REASON_PREFIXES))
        ]
        horse["reasons"] = [past_label(past), today_label(today, rider), *reasons]
    write_json("final_analysis.json", analysis)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("collect", "attach"))
    args = parser.parse_args()
    if args.action == "collect":
        collect()
    else:
        attach()

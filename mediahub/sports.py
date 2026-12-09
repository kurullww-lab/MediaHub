import csv
import math
from pathlib import Path
from collections import defaultdict
from .db import add_draft

CSV_PATH = Path("data/matches_example.csv")

def poisson_probability(k, lam):
    return math.exp(-lam) * (lam ** k) / math.factorial(k)

def analyze_csv(path=CSV_PATH):
    if not Path(path).exists():
        raise FileNotFoundError(f"Не найден файл {path}")
    rows = []
    with open(path, newline="", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            try:
                row["home_goals"] = int(row["home_goals"])
                row["away_goals"] = int(row["away_goals"])
                rows.append(row)
            except (ValueError, KeyError):
                continue
    if not rows:
        raise ValueError("В CSV нет корректных матчей.")
    home_avg = sum(r["home_goals"] for r in rows) / len(rows)
    away_avg = sum(r["away_goals"] for r in rows) / len(rows)
    return {
        "matches": len(rows),
        "home_avg": home_avg,
        "away_avg": away_avg,
        "home_win_rate": sum(r["home_goals"] > r["away_goals"] for r in rows) / len(rows),
        "draw_rate": sum(r["home_goals"] == r["away_goals"] for r in rows) / len(rows),
        "away_win_rate": sum(r["home_goals"] < r["away_goals"] for r in rows) / len(rows),
    }

def create_demo_sports_draft():
    stats = analyze_csv()
    # Это агрегатная демонстрационная модель по учебному CSV, не прогноз конкретного матча.
    max_goals = 8
    p_home = p_draw = p_away = 0.0
    for h in range(max_goals + 1):
        for a in range(max_goals + 1):
            p = poisson_probability(h, stats["home_avg"]) * poisson_probability(a, stats["away_avg"])
            if h > a:
                p_home += p
            elif h == a:
                p_draw += p
            else:
                p_away += p
    title = "Демонстрационная спортивная статистика"
    body = (
        f"В учебной выборке: {stats['matches']} матчей.\n"
        f"Средняя результативность хозяев: {stats['home_avg']:.2f}.\n"
        f"Средняя результативность гостей: {stats['away_avg']:.2f}.\n\n"
        f"Простая независимая модель Пуассона на агрегированных средних: "
        f"П1 {p_home:.1%}, X {p_draw:.1%}, П2 {p_away:.1%}.\n\n"
        "Важно: это демонстрация расчёта, а не рекомендация ставить. "
        "Выборка маленькая и учебная; для реальной оценки нужны лига, команды, "
        "достаточная история, проверка на отложенных данных и оценка неопределённости."
    )
    return add_draft("sports", title, body, "", "Статистика")

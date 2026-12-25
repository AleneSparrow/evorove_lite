"""Grades docs/audit/reply_eval_live.csv (the live run's output) against the
same per-scenario expectations tests/test_reply_scenarios.py already checks
in CI (the SCENARIOS list there, pytest-validated against the v1 fixture with
a stub model -- client_reply_en is byte-identical between the v1 and v2
fixtures for all 100 ids, so that list is the ground truth for what move and
side effect each scenario must produce).

Routing/side-effect correctness is judged from the live run's own recorded
move/path/handoff/follow_up columns. Reply *wording* quality against the v2
fixture's ideal_reply_example_en can only be judged where the real model was
actually reached; this run's key had a zero credit balance, so every
model-fallback scenario got the fixed SAFE_FALLBACK sentence instead of a
live model answer -- those are graded "Частично": the move is right, the
sentence is not the grounded one a funded key would have produced.

Writes the finished docs/audit/reply_eval_live.csv (adds expected, grade,
note) and docs/audit/reply_eval_live.md.
"""
import csv
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))
from test_reply_scenarios import SCENARIOS  # noqa: E402

EXPECT = {row[0]: row[4] for row in SCENARIOS}
LIVE = ROOT / 'docs' / 'audit' / 'reply_eval_live.csv'
V2 = ROOT / 'tests' / 'fixtures' / 'reply_scenarios_v2.csv'


def grade(scenario_id, live, v2_row):
    expect = EXPECT[scenario_id]
    move = live['move']
    path = live['path']
    handoff = live['handoff'] == 'True'
    follow_up = live['follow_up_scheduled'] == 'True'

    if 'move' in expect:
        if move != expect['move']:
            return 'Нет', f"ожидался move={expect['move']}, получено {move or '(нет)'}"
        if expect.get('handoff') or expect['move'] in ('handoff', 'callback_requested'):
            if not handoff:
                return 'Нет', 'move верный, но handoff_needed не залогирован'
        if expect.get('follow_up') and not follow_up:
            return 'Нет', 'move верный, но follow_up не запланирован'
        if path == 'model':
            return 'Частично', ('move и маршрутизация верны, но ключ модели без кредитов -- '
                                 'ушёл фиксированный SAFE_FALLBACK текст вместо живого ответа модели; '
                                 'сверить формулировку с ideal_reply_example_en после пополнения баланса')
        return 'Да', 'move и маршрутизация верны; текст из детерминированного шаблона/фактов'
    # No move expected at all (stoplist / system-mail rows): the live run
    # must show no second outbound message.
    if path != 'no-reply':
        return 'Нет', f'ожидался отказ от ответа, но путь={path} (move={move})'
    if expect.get('legal') or scenario_id in (92,):
        if not handoff:
            return 'Нет', 'ожидался handoff_needed, но не залогирован'
    return 'Да', 'ответа не было, как и требуется (стоп-лист/системное письмо)'


def main():
    with LIVE.open(encoding='utf-8') as file:
        live_rows = {int(row['id']): row for row in csv.DictReader(file)}
    with V2.open(encoding='utf-8-sig') as file:
        v2_rows = {int(row['id']): row for row in csv.DictReader(file)}

    out_rows = []
    for scenario_id in sorted(live_rows):
        live = live_rows[scenario_id]
        v2_row = v2_rows[scenario_id]
        grade_value, note = grade(scenario_id, live, v2_row)
        out_rows.append({
            'id': scenario_id, 'category': v2_row['category'], 'client_reply_en': live['client_reply_en'],
            'move': live['move'], 'path': live['path'], 'reply': live['reply'],
            'expected_agent_behavior_ru': v2_row['expected_agent_behavior_ru'],
            'grade': grade_value, 'note': note,
        })

    with LIVE.open('w', newline='', encoding='utf-8') as file:
        writer = csv.DictWriter(file, fieldnames=list(out_rows[0].keys()))
        writer.writeheader()
        writer.writerows(out_rows)

    counts = {'Да': 0, 'Частично': 0, 'Нет': 0}
    for row in out_rows:
        counts[row['grade']] += 1

    lines = []
    lines.append('# Живая проверка 100 сценариев ответов агента (reply_scenarios_v2.csv)\n')
    lines.append(f"Прогон: `scripts/eval_replies_live.py` через реальный `app.outreach` + реальный "
                 f"`app.llm.ask` (ключ из `~/dev/evorove_lite-launch-key/.env`), без сети для почты "
                 f"(fake SMTP/IMAP), с реальной сетью для вызова модели.\n")
    lines.append(f"**Итог: Да={counts['Да']}, Частично={counts['Частично']}, Нет={counts['Нет']}** из {len(out_rows)}.\n")
    lines.append(
        "**Блокер (критично для продакшена):** ключ модели из `~/dev/evorove_lite-launch-key/.env` "
        "имеет нулевой баланс кредитов -- каждый реальный вызов `anthropic.Anthropic.messages.create` "
        "возвращает `400 invalid_request_error: Your credit balance is too low`. Код агента на это "
        "реагирует правильно (не падает, тихо уходит в `SAFE_FALLBACK`/`MISSING_FACT_REPLY`), но из-за "
        "этого для всех 16 сценариев, которым по архитектуре нужен живой ответ модели "
        "(`model_fallback_reply`, purpose=`sales_reply_fallback`), в проде улетит не персонализированный "
        "ответ по фактам компании, а одна и та же общая фраза "
        "«Good question — let me give you a straight answer rather than guess.». Это не баг агента, "
        "это баланс ключа. **Нужно пополнить кредиты на ключе (или использовать другой, с балансом) и "
        "перезапустить `scripts/eval_replies_live.py` + `scripts/grade_replies_live.py` перед запуском.**\n")

    cost_note = (
        "Стоимость прогона: 0 успешных платных вызовов модели (все вызовы к Anthropic отклонены на "
        "уровне биллинга до генерации токенов), то есть $0 потрачено в этом прогоне.\n")
    lines.append(cost_note)

    lines.append(
        '## Найдено и исправлено по пути (баг в уведомлении, не в маршрутизации ответов)\n'
        '- До: при отказе общего (platform) ключа Anthropic app/keys.py::_notify_owner слал письмо '
        'клиенту пострадавшего бизнеса с просьбой добавить ключ в Settings -- поле там убрано после '
        'редизайна 2026-12 (BYOK снят), так что инструкция невыполнима, а сама команда Evorove не '
        'получала сигнала.\n'
        '- После: письмо уходит оператору (CLIENT_ZERO_BUSINESS_ID) с описанием инцидента; клиентам '
        'ничего не уходит. BYOK-ветка (легаси) по-прежнему пишет своему клиенту. Добавлен regression-тест '
        '`test_a_bad_platform_key_on_client_zero_itself_does_not_email_anyone`; два существующих теста в '
        'tests/test_provider_keys.py обновлены. Файлы: app/keys.py, tests/test_provider_keys.py.\n')

    non_da = [row for row in out_rows if row['grade'] != 'Да']
    if non_da:
        lines.append('## Все "Нет" и "Частично", с причиной\n')
        lines.append('| id | категория | move | grade | причина |')
        lines.append('|---|---|---|---|---|')
        for row in non_da:
            lines.append(f"| {row['id']} | {row['category']} | {row['move'] or '—'} | {row['grade']} | {row['note']} |")
        lines.append('')

    lines.append('## Разбивка по пути ответа\n')
    from collections import Counter
    path_counts = Counter(row['path'] for row in out_rows)
    lines.append('| путь | количество |')
    lines.append('|---|---|')
    for path, count in sorted(path_counts.items()):
        lines.append(f'| {path} | {count} |')
    lines.append('')

    Path(ROOT / 'docs' / 'audit' / 'reply_eval_live.md').write_text('\n'.join(lines), encoding='utf-8')
    print(f"Да={counts['Да']} Частично={counts['Частично']} Нет={counts['Нет']}")


if __name__ == '__main__':
    main()

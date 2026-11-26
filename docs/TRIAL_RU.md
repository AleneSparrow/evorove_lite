# Пробный период 3 дня — Lemon Squeezy

В кабинете Lemon Squeezy **ничего не менялось из этого репозитория**. Ниже — что нужно включить вручную. Источники: [Free Trials](https://docs.lemonsqueezy.com/help/products/free-trials), [Setting Up a Free Trial for Your SaaS](https://docs.lemonsqueezy.com/guides/tutorials/saas-free-trials), [Create a Checkout](https://docs.lemonsqueezy.com/api/checkouts/create-checkout), [Event Types](https://docs.lemonsqueezy.com/help/webhooks/event-types).

Мы используем trial **с платёжным методом** (Lemon Squeezy захватывает карту на checkout и списывает первую оплату в конце trial, если подписку не отменили).

## Варианты Starter и Pro

1. Войдите в [Lemon Squeezy Dashboard](https://app.lemonsqueezy.com/).
2. Слева: **Store → Products**. Откройте продукт Evorove (один продукт, два subscription-варианта).
3. Откройте вариант **Starter**.
4. В блоке **Pricing** должен быть тип **Subscription**.
5. Включите переключатель **Subscription has free trial?**.
6. Длина: число **3**, единица **Day(s)** (не Week/Month/Year).
7. Сохраните вариант.
8. Повторите шаги 3–7 для варианта **Pro**.
9. Убедитесь, что `LEMONSQUEEZY_VARIANT_STARTER` и `LEMONSQUEEZY_VARIANT_PRO` в `.env` указывают на эти два варианта.

Trial задаётся **на варианте**, не на магазине. У Starter и Pro может быть разная длина; нам нужна одинаковая: 3 дня.

## Что приходит в webhook

Отдельного события `trial_started` у Lemon Squeezy нет. Статус и дата живут в объекте Subscription.

| Когда | События | `attributes.status` | Что делать в приложении |
| --- | --- | --- | --- |
| Checkout с trial | `subscription_created` (+ обычно `order_created`) | `on_trial` | Полный доступ тарифа. Сохранить `trial_ends_at`. |
| Первый платёж после trial прошёл | `subscription_updated`, `subscription_payment_success` | `active` | Обычный платный доступ. |
| Первый платёж не прошёл | `subscription_updated`, `subscription_payment_failed` | `past_due` (потом `unpaid` / `expired`) | Доступ закрыть. |
| Отмена во время trial | `subscription_cancelled` и `subscription_updated` | `cancelled` | Доступ по `ends_at`; если срок уже наступил — доступа нет. |
| Подписка закончилась | `subscription_expired` и `subscription_updated` | `expired` | Доступа нет. |

Поле **`trial_ends_at`** есть в Subscription (API и webhook), формат ISO-8601 UTC, пример: `2023-01-24T12:43:48.000000Z`. Его же можно показать на доске.

Подпишитесь минимум на `subscription_created` и `subscription_updated`. У нас уже обрабатываются также `subscription_cancelled`, `subscription_resumed`, `subscription_expired`, `subscription_paused`, `subscription_unpaused` и invoice-события. Новый endpoint для trial не нужен.

Проверка webhook: **Settings → Webhooks** → ваш HTTPS `/billing/webhook`. События подписки должны быть включены, как для обычной оплаты.

## Повторный trial

Lemon Squeezy **не** блокирует второй trial тому же покупателю. Это делает приложение:

- Checkout API: `checkout_options.skip_trial = true`, если этот **email** или Lemon Squeezy **`customer_id`** уже забирали trial.
- Webhook: повторный `on_trial` для того же email/`customer_id` **не** открывает доступ; `ls_subscription_id` сохраняется, чтобы следующий `active` после оплаты применился.

В кабинете ничего дополнительно включать не нужно. Не ставьте trial только на один из двух вариантов.

## Переменные приложения

Необязательные, с разумными умолчаниями:

- `TRIAL_MAX_SENDS` — потолок исходящих писем за весь trial, по умолчанию `30`.
- `TRIAL_MAX_SEARCH_RUNS` — потолок поисков (включая preview) за весь trial, по умолчанию `1`.

Письмо «Your trial ends tomorrow» уходит через системную почту (`SYSTEM_SMTP_*`, Resend), за 24 часа до `trial_ends_at`, один раз, со ссылкой на управление подпиской.

# Проверка Google для «Connect Gmail»

Это инструкция для тебя, не для клиента. Ничего из этого документа само в Google не отправляется. Пока приложение в тестовом режиме, подключить Gmail могут только адреса, которые ты сама добавила как тестовых пользователей.

Два разрешения, которые просит Evorove:

- `https://www.googleapis.com/auth/gmail.send` — отправить письмо от имени ящика. У Google это **sensitive** scope.
- `https://www.googleapis.com/auth/gmail.readonly` — читать входящие, чтобы увидеть ответ. У Google это **restricted** scope.

Шире не просим: не удаляем почту, не меняем настройки, не трогаем диск и календарь. Вход на сайт — отдельная история; эта кнопка только про почту.

Пока Google не проверил restricted-доступ, обычные люди увидят предупреждение «unverified app» и часто не смогут подключить ящик. Для своих тестов это нормально. Для клиентов на evorove.com — нет. Ниже порядок, как дойти до проверки, не нажимая «Submit» за тебя.

## 1. Проект в Google Cloud

1. Открой [Google Cloud Console](https://console.cloud.google.com/).
2. Создай проект (или возьми тот же, что для входа через Google, если задача 21 уже влита). Имя может быть просто `Evorove`.
3. В проекте запомни **Project number** и **Client ID** — они понадобятся в заявке и в видео.

## 2. Включить Gmail API

1. APIs & Services → Library.
2. Найди **Gmail API** → Enable.
3. Другие Google API для этой кнопки не нужны.

## 3. OAuth consent screen (сейчас это Branding + Data Access)

1. APIs & Services → [OAuth consent screen / Branding](https://console.cloud.google.com/auth/branding).
2. User type: **External** (клиенты — не сотрудники твоего Workspace).
3. App name: `Evorove`. Support email: тот, куда Google будет писать (лучше твой).
4. App domain:
   - Application home page: `https://evorove.com/`
   - Privacy policy: `https://evorove.com/privacy`
   - Terms of service: `https://evorove.com/terms` (не обязательно, но лучше дать).
5. Authorized domains: `evorove.com`.
6. Developer contact: твоя почта, которую ты читаешь.

Домашняя страница должна открываться без входа, описывать продукт и вести на Privacy и Terms. Лендинг evorove.com это уже делает. В Privacy есть раздел «Google user data (Limited Use)» — его Google будет искать.

## 4. OAuth-клиент

1. Clients → Create credentials → OAuth client ID → **Web application**.
2. Authorized JavaScript origins: `https://evorove.com` (для локалки отдельно `https://localhost:8000`).
3. Authorized redirect URIs:
   - `https://evorove.com/app/settings/gmail/callback`
   - для своей машины: `https://localhost:8000/app/settings/gmail/callback`
4. Client ID и Client secret положи в `.env` как `GOOGLE_CLIENT_ID` и `GOOGLE_CLIENT_SECRET`. Это те же имена, что для входа на сайт (задача 21), если она уже влита. Секреты в git не клади.

Локальный и боевой клиент лучше держать разными: тестовый проект не отправляй на проверку.

## 5. Тестовый режим (до проверки)

Publishing status оставь **Testing**. Так можно жить месяцами, пока не подаёшь.

1. Audience / Test users → добавь свои Gmail-адреса (до 100).
2. Только они пройдут Connect Gmail. Остальные увидят, что приложения нет в списке.
3. У тестового приложения (User type **External**, Publishing status **Testing**) refresh-токен живёт **7 дней** с момента согласия. Это правило Google, не наше: [OAuth 2.0 — Refresh token expiration](https://developers.google.com/identity/protocols/oauth2#expiration) и [Manage App Audience](https://support.google.com/cloud/answer/15549945). Исключение — только identity-скопы (`userinfo.email`, `userinfo.profile`, `openid`). `gmail.send` и `gmail.readonly` в исключение не входят, токен сгорает.
4. Когда 7 дней прошли, Google отвечает `invalid_grant` с текстом «Token has been expired or revoked.» — то же, что при отзыве доступа. Evorove не роняет шедулер: статус ящика становится **Reconnect needed**, отправка ставится на паузу, владельцу уходит одно письмо, на Settings остаётся кнопка Connect Gmail. Повторный сбой второе письмо не шлёт. После проверки Google (In production) срок токена обычный.
5. Тестовый пользователь всё равно увидит жёлтый экран «Google hasn’t verified this app» — нажать Advanced → Go to Evorove (unsafe). Для своих рук это ок, клиенту так не показываем.

Пока так: создаёшь проект, включаешь API, ставишь Testing, добавляешь себя, проверяешь кнопку на staging. На проверку не подаёшь, пока не будут готовы Privacy, видео и (для readonly) CASA.

## 6. Что Google хочет увидеть на сайте

- **Домашняя страница** на том же домене, публичная, про этот продукт, со ссылками на Privacy и Terms.
  Документ Google: [Application home page requirements](https://developers.google.com/identity/protocols/oauth2/production-readiness/restricted-scope-verification#application-home-page-requirements).
- **Privacy policy** на том же домене, в OAuth-форме указан URL. В тексте должно быть:
  - какие данные Google мы берём и зачем;
  - что использование следует [Google API Services User Data Policy](https://developers.google.com/terms/api-services-user-data-policy), включая **Limited Use**;
  - что данные не идут в рекламу и не продаются;
  - как отключить доступ и как удалить данные.
  Страница `/privacy`, раздел «Google user data (Limited Use)».
- **Видео-демо** (unlisted на YouTube), на английском. Снять самой, когда кнопка уже работает:
  1. Зайти в Settings → Mailbox → Connect Gmail.
  2. Показать весь экран согласия Google **на английском** (переключатель языка внизу слева): имя приложения Evorove, в адресной строке свой Client ID, оба scope (send и readonly).
  3. После согласия показать, что письмо уходит с этого ящика и что ответ появляется на доске.
  4. Коротко голосом: send — чтобы писать от имени владельца; readonly — чтобы читать ответы. Ничего больше не просим.
  Требования к ролику: [Demo video](https://support.google.com/cloud/answer/13804565) и раздел про видео в [restricted scope verification](https://developers.google.com/identity/protocols/oauth2/production-readiness/restricted-scope-verification).

## 7. Подача на проверку (когда скажешь — не сейчас)

Порядок у Google сейчас такой (обновлено 10 ноября 2026): сначала бренд, потом доступ к данным.

1. Довести Branding до **Ready to publish** и опубликовать. Без этого Data Access не примут. [Как подать бренд](https://developers.google.com/identity/protocols/oauth2/production-readiness/restricted-scope-verification#how-to-submit-your-app-for-brand-verification).
2. OAuth Verification Center → Data Access → объявить оба scope.
3. Для каждого — зачем он нужен и почему более узкого мало:
   - `gmail.send`: отправить письмо с ящика клиента. Это sensitive. Видео: нажал Connect → ушло письмо.
   - `gmail.readonly`: прочитать ответ. Это restricted. Видео: ответ пришёл на доску. Более узкий `gmail.metadata` тела письма не даёт, без тела ответить нельзя.
4. Тип приложения по [политике Gmail](https://developers.google.com/workspace/workspace-api-user-data-developer-policy#appropriate-access-to-and-use-of-gmail-scopes): CRM / productivity, письма с согласия владельца ящика. Не bulk-спам без согласия получателя: у нас отписка, тихие часы, лимит, стоп-лист.
5. Ссылка на видео, до трёх ссылок на страницы продукта (Settings, доска, Privacy).
6. Ждать письма Trust & Safety на support/developer contact. Отвечать с той же почты. Сроки — часто недели, с CASA дольше.

Пока статус Testing, клиентам кнопку не обещай как «просто войди в Google». После approve переключи Publishing на **In production**.

## 8. Что такое CASA и как его пройти

`gmail.readonly` — restricted. Мы храним токен и письма на своём сервере, значит Google требует **security assessment**: сторонний аудит по программе [CASA](https://appdefensealliance.dev/casa) (Cloud Application Security Assessment) Альянса App Defense.

Простыми словами: лаборатория, которую признаёт Google, проверяет, что приложение не разбрасывается почтой людей. Не «наш внутренний чеклист», а формальный отчёт. Без письма лаборатории (Letter of Assessment / Letter of Verification) restricted scope для публичных пользователей не утвердят. Потом то же самое **раз в 12 месяцев**.

Актуально:

- [Restricted scope verification — Security assessment](https://developers.google.com/identity/protocols/oauth2/production-readiness/restricted-scope-verification#security-assessment)
- [CASA overview](https://appdefensealliance.dev/casa)
- [Certify your app](https://appdefensealliance.dev/casa/certify-your-app) — как начать
- [CASA GitHub / требования](https://github.com/google/appdefensealliance)
- Ежегодное продление: [Annual recertification](https://support.google.com/cloud/answer/13463816)

Как это обычно выглядит (детали в письме Google, не выдумывай форму):

1. Подаёшь Data Access на restricted scopes. Google решает assurance level (часто AL2 / lab-verified, если данные идут через твой сервер).
2. Приходит письмо: зарегистрироваться в портале CASA, завести кейс, уложиться примерно в 30 дней с момента старта кейса.
3. Выбрать лабораторию из списка Google (это платная услуга, цена у лаборатории, не у нас).
4. Лаборатория смотрит то, что в CASA: пароли и сессии, доступ, TLS, хранение секретов, обновления, логи. Токен Gmail у нас в Fernet из `SECRET_KEY`; пароли ящика тоже.
5. Чинишь то, что лаборатория нашла. Получаешь Letter of Assessment.
6. Грузишь письмо в заявку Google. После approve раз в год Google напомнит на owner/editor проекта и на contact email — не забудь, что эти адреса живые.

Самосканирование CASA Google больше не считает финальной проверкой; ориентир — инструкция в их письме и страница лабораторий. Не начинай оплату лаборатории, пока Trust & Safety явно не скажет уровень и не пришлёт ссылку на портал.

## 9. Чего не делать

- Не просить `https://mail.google.com/` и `gmail.modify` «на всякий случай».
- Не обещать в заявке и на сайте число лидов, ответов или сделок.
- Не включать в видео вход в чужой аккаунт или рассылку без отписки.
- Не класть Client secret в репозиторий и в чат.
- Не жать Submit, пока Privacy, лендинг и видео не совпадают с тем, что реально делает кнопка.

Когда будешь готова подавать — отдельным сообщением, этот документ сам ничего не отправляет.

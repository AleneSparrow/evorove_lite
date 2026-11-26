# Google Calendar

Evorove’s calendar connection is a **separate OAuth consent** from signing in to Evorove. The owner clicks **Connect Google Calendar** on Settings, signs in to Google, and Evorove can read free/busy and create events on calendars they own.

Environment: `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` (the same Web client as Evorove login if that is already configured; otherwise a dedicated OAuth client). Redirect URI:

```text
https://YOUR_DOMAIN/app/settings/calendar/callback
```

Scopes requested (sensitive, not restricted):

- `https://www.googleapis.com/auth/calendar.freebusy`
- `https://www.googleapis.com/auth/calendar.events.owned`
- `https://www.googleapis.com/auth/calendar.calendarlist.readonly`

## Enable the API and scopes

1. In [Google Cloud Console](https://console.cloud.google.com/) open the project that holds the OAuth client.
2. APIs & Services → Library → enable **Google Calendar API**.
3. APIs & Services → Credentials → the OAuth 2.0 Web client. Add the redirect URI above (and `https://localhost:8000/app/settings/calendar/callback` for local checks). Put the client ID and secret in `/opt/evorove/.env` as `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET`.
4. APIs & Services → OAuth consent screen → Data Access (or Scopes). Add the three Calendar scopes above. Do **not** add Gmail, Drive, or other restricted-scope APIs for this feature.
5. Put the app in **Testing** and add the owner’s Google account as a test user. Connect from Settings should work for those accounts without a verification review.

## Publishing (sensitive-scope verification)

These Calendar scopes are **sensitive**. Google’s restricted-scope families (Gmail, Drive, Chat, Fit, and similar) are not used here, so a CASA security assessment is not required for Calendar, but a public app still needs Google’s sensitive-scope verification before any Google account can connect.

In words, the publishing path is:

1. Finish the OAuth consent screen: app name, support email, logo, privacy policy URL, authorized domains.
2. Record a demo video: the consent screen showing the three Calendar scopes, then Settings → Connect Google Calendar, then a booking that creates an event (free/busy used, guest invited).
3. Submit the app for verification and list only those three scopes, with a written justification: read free/busy so buyers are offered real openings; create events on calendars the owner owns, including a Google Meet link when they chose Meet; list calendars so the owner can pick which one to book.
4. Wait for Google’s review (often up to about ten days). Until it is approved, keep the app in Testing and only test users can connect. After approval, move the consent screen to **In production**.
5. If Google asks for a security assessment, that applies to **restricted** scopes. This feature does not request those; push back to the Calendar-only scope list rather than adding Gmail or Drive.

Until verification is done, an unverified-app warning is expected for anyone who is not a test user. That is Google’s control, not an Evorove bug.

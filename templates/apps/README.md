# Starters for ideas

A starter is a small finished product that somebody fits to an idea by answering a few questions. The starters are in
[`backend/app/resources/app_starters`](../../backend/app/resources/app_starters), because the API image contains only that folder.

| Starter | Kind | What it is |
| --- | --- | --- |
| `collect` | app | A public form and a private list with search, states and a table to download |
| `website` | app | A website from your texts, changed in the browser |
| `catalogue` | app | Items with pictures and prices, and orders |
| `tracker` | app | Own numbers over time with charts |
| `quiz` | app | A quiz with points, or a survey with results |
| `calculator` | app | Fields and formulas |
| `small-api` | app | A JSON API with an OpenAPI document |
| `watch-page`, `watch-numbers`, `daily-summary`, `check-list` | line | Production lines with their times |

## Try one

An app needs only Python 3.12 or newer. From the folder `backend`:

```python
from pathlib import Path
from app.services.ideas_starters import starter_files

folder = Path("../my-app")
folder.mkdir()
for name, text in starter_files("collect", {"name": "Garden club"}).items():
    (folder / name).write_text(text, encoding="utf-8")
```

Then start `python app.py` in that folder with `PORT=8080` and `DATA_DIR=./kept`. The first visit of `/owner` sets the password of the owner.
When it is forgotten, start the app once with a new word in `OWNER_RESET`. If the app is open to everyone, set it to private first: otherwise the first visitor could choose the new password.

## Write one

Add a folder with `starter.yaml`. The tests find it by itself; add answers for it in `backend/app/tests/test_app_starters.py`.

- `id` is the name of the folder. `name` and `about` are for people. `kind` is `app` or `line`.
- `strong` and `words` are the words of a wish that speak for the starter, by language. `strong` counts three times. `book*` also finds booking.
- `questions` have `id`, `text` and `type`: `text`, `long_text`, `number`, `yes_no`, `choice`, `choices`, `lines`, `list`, `table`, `url`,
  `time`, `timezone`, `colour` or `language`. Optional are `default`, `example`, `help`, `required`, `more` (folded), `min`, `max`, `limit`, `least`, `most` and `when`.
- `presets` are filled-in answers for a common use, such as bookings. `rules` check answers against each other.
- An app has `settings`, which become `settings.json`. `{{name}}` is replaced by an answer. Answers never go into program code.
- An app has `checks`: requests that must work after the start.
- A line has `definition`, `rule`, `plan` and `needs`. There an answer is `{{answer:name}}`, because `{{...}}` belongs to the line itself.

The files of an app are added to those in `kit`: pages, forms, the private area, the database and the texts in five languages. An app

- uses only the Python standard library, so that nothing has to be downloaded for it;
- listens on `PORT`, answers `GET /health` and writes only below `DATA_DIR`;
- escapes everything it shows, protects its forms with a token and limits what it accepts;
- works on a phone, in light and dark, with the keyboard and from right to left.

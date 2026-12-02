name: Этап 1 - загрузка объявлений

# Запускается ТОЛЬКО вручную (кнопка "Run workflow" во вкладке Actions)
on:
  workflow_dispatch:

jobs:
  fetch:
    runs-on: ubuntu-latest
    timeout-minutes: 5
    steps:
      - name: Скачать код репозитория
        uses: actions/checkout@v4

      - name: Установить Python
        uses: actions/setup-python@v5
        with:
          python-version: "3.12"

      - name: Установить зависимости
        run: pip install -r requirements.txt

      - name: Загрузить объявления
        run: python scripts/stage1_fetch.py

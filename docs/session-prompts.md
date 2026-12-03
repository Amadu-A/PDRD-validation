<!-- docs/session-prompts.md -->

# Сессионный редактор промптов VLM

Кнопка **Промпты** в шапке доступна любому пользователю с действующей сессией. Гость видит подсказку о входе. В окне выбираются группа и вкладка. Редактор показывает исходную версию, состояние и поля данных. Черновики хранятся в открытом окне. **Применить для сессии** атомарно применяет их и закрывает окно. **Восстановить исходный** возвращает выбранной вкладке точный текст из кода. При обычном закрытии окно запрашивает подтверждение сброса черновиков.

## Каталог инструкций

Базовые тексты Analysis Service хранятся в [prompt_resources.py](../services/analysis-service/src/pdrd_analysis_service/application/prompt_resources.py). [prompt_catalog.py](../services/analysis-service/src/pdrd_analysis_service/application/prompt_catalog.py) вычисляет версии SHA-256 и формирует запросы. Поля `{{…}}` заменяются данными конкретного задания на этапе выполнения. Если пользователь убрал поле из инструкции, передаваемые через него данные добавляются отдельным блоком.

| Этап и потребитель | Идентификаторы |
| --- | --- |
| Understanding, извлечение страницы, компактный ответ и повтор для нетабличных данных | `understanding.page`, `understanding.facts`, `understanding.equipment`, `understanding.graphics`, `understanding.non_table`, `understanding.compact_response`, `understanding.sparse_fields`, `understanding.output_format` |
| Проверка комбинированного PDF/CAD-источника и повтор структурированного запроса | `system.combined`, `system.retry` |
| Check Norms, инструкции N-first и контекст D/U | `normative.system`, `normative.section`, `normative.check`, `normative.document`, `normative.evidence`, `normative.discovery`, `normative.continuation` |
| Предметные вопросы для гипотез, поиска и проверки норм | `normative.questions_general`, `normative.questions_water`, `normative.questions_heat`, `normative.questions_electric`, `normative.questions_automation`, `normative.questions_construction`, `normative.questions_ground`, `normative.questions_piping`, `normative.questions_drawing`, `normative.questions_references` |
| Проверка конкретного проектного факта | `normative.hypothesis_purpose`, `normative.hypothesis_parameter`, `normative.hypothesis_sheet`, `normative.hypothesis_group`, `normative.hypothesis_relation`, `normative.hypothesis_reference`, `normative.hypothesis_quantity` |
| T-first | `technical_assignment.system`, `technical_assignment.check` |
| Пояснительная записка и межстраничная проверка | `project_context.validate`, `document.consistency` |
| Проверка графической области и локализация замечания | `graphics.refine`, `graphics.question`, `graphics.localization` |
| Извлечение и уточнение строк спецификации в PDRD | `specification.graphical_rows`, `specification.refine` |
| Чтение паспорта и определение изготовителя в EQ | `equipment.document`, `equipment.manufacturer` |
| Finalization и проверка кандидатов по найденным нормам | `finalization.findings`, `finalization.normative` |

В каталоге 47 собственных инструкций PDRD. Промптами извлечения спецификаций управляет Spec Extracting AI. Document Service передаёт PDF, страницы и шифр проекта через опубликованный `POST /api/v1/extractions`, проверяет состояние и сохраняет `result.json` в локальном артефакте. Поля сессионного редактора в запросе к Spec отсутствуют.

Docling выполняет OCR и извлечение таблиц по существующему контракту. Knowledge Service выполняет поиск, индексацию и обращается к эмбеддингам. Gateway и n8n передают ссылки на снимки. Equipment Search вызывает Analysis Service для чтения паспорта и получает его инструкции по снимку задания. Тексты страниц, изображения, источники, JSON Schema и правила подтверждения замечаний задаются отдельными программными контрактами.

## Сессия и снимок задания

Gateway хранит применённые правки во временной SQLite на `tmpfs` с ключом серверной сессии. Запись проверяет Origin и CSRF. Обновление страницы сохраняет доступ к правкам до конца действующей сессии. После выхода или отзыва доступ закрывается сразу. Фоновая проверка удаляет просроченные и отозванные записи с интервалом в минуту, когда Auth Service доступен. При перезапуске Gateway временное хранилище очищается.

При создании задания Gateway фиксирует базовые версии, действующие тексты, их версии и SHA-256 всего снимка в артефакте исходного запроса. `GET /api/v1/analyses/{job_id}/prompt-snapshot` защищён теми же правами, что результат задания. В очередь и n8n передаётся только ссылка на артефакт и его digest. Этапы VLM внутри PDRD и их повторы читают один снимок. Кэш ПЗ учитывает версию инструкций классификации и повтора. Результаты извлечения EQ с сессионными правками сохраняются в области конкретного задания. Старое `section.system_prompt` остаётся в хранилище и используется прежними заданиями, запущенными без снимка. Для нового задания содержание `normative.section` берётся из каталога.

## Развёртывание и приёмка

1. Дождитесь завершения текущих анализов. Из поставляемой версии импортируйте, сохраните и опубликуйте в n8n `analysis-v2-pdf.json`, `analysis-v2-cad.json` и `analysis-v2-pdf-cad.json`. Сохраните рабочие пути webhook. Старое опубликованное определение не подтверждает digest снимка.
2. В PDRD выполните `bash ops/check-quality.sh`, `bash scripts/up.sh` и `bash scripts/check-stack.sh`.
3. В двух независимых профилях Edge войдите, измените Understanding только в первом и запустите по заданию на одном PDF. Сверьте идентификаторы и `version` у `understanding.page` через API снимка. Повторно примените другую правку во время анализа. Проверьте, что digest первого задания остался прежним, а следующий запуск получил новый. Восстановите исходную вкладку и сравните её версию с `base_version` в следующем задании.
4. Проверьте гостевую кнопку, выход, повторный вход, смену вкладок и предупреждение о черновиках. Для PDF с ТЗ, ПЗ и спецификацией включите соответствующие опции. Проверьте завершение стадий, ссылки на источники, скачивание PDF и сохранение геометрии/решений Review. Отдельно выполните CAD и PDF+CAD по опубликованным workflow.

Если Docker исчерпал автоматический пул адресов, выполните `PDRD_QUALITY_TEST_SUBNET=<свободная IPv4-подсеть в CIDR> bash ops/check-quality.sh`. Скрипт применяет подсеть только к шести временным интеграционным сетям. Они создаются по очереди и очищаются после запуска каждого набора.

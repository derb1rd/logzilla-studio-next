"""K8s Fetch — сбор логов подов из Kubernetes напрямую через API-сервер.

Отдельный bounded context: ничего в app/contract.py и app/parse_service.py не
меняется. Единственная точка стыковки — server.py собирает NDJSON-текст
(container_name + log на строку) и прогоняет его через тот же parse_service.parse(),
что и ручной ввод (см. _handle_k8s_fetch_and_parse).
"""

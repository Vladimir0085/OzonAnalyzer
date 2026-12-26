# OZ Price Analyzer 0.5.135

- Завершение исправления отмены: `auto_wb_after_ozon` теперь сразу возвращает `None`
  для последнего Ozon-задания в состоянии `cancelled` (даже если marker ещё не создан).
  `auto_wb_after_ozon_for_home` в этом случае вызывает `close_orphaned_ozon_chrome`.
  Это не даёт фоновому работнику запустить WB после нажатия «Остановить проверку цен»
  и закрывает automation Chrome, принадлежащий ОА.

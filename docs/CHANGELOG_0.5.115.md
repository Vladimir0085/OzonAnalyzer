# OZ Price Analyzer 0.5.115
- Автоматический Ozon теперь запускается в том же `chrome-automation`, что и WB: `launch_pending_chrome` использует `launch_automation_chrome(monitoring_start_url(job))`.
- Расширение 0.7.2 установлено пользователем через chrome://extensions в automation профиль; его связь подтверждена: LAST_SEEN обновляется. Командные --load-extension убраны.
- Если Ozon открыл automation Chrome и процесс ещё жив после задания, WB использует тот же PID/окно; закрывается только он. Закрытие штатное, без /F.
- Проверка ожидает новый Ozon job в automation профиле.

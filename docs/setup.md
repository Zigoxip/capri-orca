# Настройка Windows

## Базовая установка

1. Установите Orca и обычный Capri-Syn. Для этой сборки подойдет пакет и комплект голоса из Capri-Syn 1.3.0. При установке официального клиента создайте графический пакет и комплект `voice`. Synaps можно взять из официальной установки или релиза 0.12.0. [Инструкция Capri-Syn](https://github.com/HaseebKhalid1507/capri-syn/blob/52246a3af3023473c52bd6ce869319519bee8c7e/docs/INSTALL.md#windows), [релизы Synaps](https://github.com/HaseebKhalid1507/SynapsCLI/releases)
2. Установите Git, Rust через rustup и Visual Studio Build Tools с компонентами C++ и Windows SDK. Запустите `scripts\Build.ps1` из этого репозитория. Он подготовит `.build\capri-syn` на зафиксированном коммите `52246a3af3023473c52bd6ce869319519bee8c7e`, применит патч и соберёт `synaps-avatar.exe`. `-PatchOnly` выполняет подготовку исходников без компиляции.
3. Укажите каталоги пакета и `voice` и путь к Synaps. В пакете находятся `sprites.json` и `persona.md`. Комплект `voice` содержит `python\python.exe`. `-ModelsDirectory` можно указать сразу, если есть папка моделей голоса из официальной установки.

```powershell
$pack = 'C:\path\to\capri-pack'
$voice = 'C:\path\to\capri-voice-bundle'
$synaps = 'C:\path\to\synaps.exe'
.\scripts\Build.ps1
.\scripts\Prepare-Runtime.ps1 -PackDirectory $pack -VoiceDirectory $voice -SynapsExe $synaps
$capriRuntime = Join-Path $env:LOCALAPPDATA 'CapriOrca'
& "$capriRuntime\Launch.ps1"
```

4. В трее откройте настройки **Brain** и подключите свой Synaps. Модель выбирается там же. Для снимков используйте модель с поддержкой изображений. Уровень размышлений нового профиля по умолчанию `low`. Файл `config-synaps\synaps-avatar\persona.md` создаётся из персонажа пакета и [дополнения](../runtime/persona-addon.md).

`Launch.ps1 -Indicator` запускает индикатор Orca без чата Synaps. `-Stop` закрывает окно и мост, `-Restart` перезапускает их. Чтобы обычная и изменённая Капри не претендовали на одну горячую клавишу, закрывайте один экземпляр перед запуском другого.

## Русский голос

- Для микрофона нужны модели исходного голосового комплекта в `models`. Whisper `small` использует `ggml-small-q5_1.bin`. Вариант `turbo-cuda` дополнительно использует `ggml-large-v3-turbo-q5_0.bin` и сборку `whisper-server.exe` с CUDA в `pet-runtime\whisper-cuda`.
- Для русского слова активации положите x64 `libvosk.dll` с её библиотеками в `app\voice\wake-ru\dll`, а модель `vosk-model-small-ru-0.22` распакуйте в `app\voice\wake-ru`. [Vosk API](https://github.com/alphacep/vosk-api), [модели Vosk](https://alphacephei.com/vosk/models)
- Скопируйте [пример аудионастроек](../examples/russian-audio.example.json) в `russian-audio.json` профиля. Выберите `voice` и `recognition`, затем включите **Voice Mode** в трее. Голос можно вызвать сочетанием, которое показывает меню, или словом активации.
- Для Piper положите модель `ru_RU-irina-medium.onnx` с её `.onnx.json` в `pet-runtime` и установите `piper-tts` в тот же runtime. Для Silero положите `v5_6_ru.pt` в `pet-runtime\silero` и совместимый PyTorch туда же в `python`. Ксения выбирается как `xenia` или `kseniya` в зависимости от набора голосов модели.
- Для `qwen-capri` подготовьте CUDA-совместимый PyTorch и `qwen-tts`, `faster-qwen3-tts`, `soundfile` и `safetensors`. Модуль ищет зависимости в `pet-runtime\qwen\python`, `fast` и `sox-pure`, а модели — в `pet-runtime\qwen\models\design` и `base`. Используются Qwen3-TTS 12Hz 1.7B VoiceDesign и 0.6B Base. В каталоге профиля запустите комплектный Python с `qwen_voice.py design`, затем с `qwen_voice.py cache-reference`. Эти команды локально создают собственный голосовой референс и кэш. Piper Irina пригодится как запасной голос. [Официальный проект Qwen3-TTS](https://github.com/QwenLM/Qwen3-TTS)

## Дополнительные интеграции

Комментатор включается из трея. Расширение поиска комментариев ставится при подготовке профиля. Режим снимает активное окно и передаёт изображение выбранной модели. Окно заблокированной сессии пропускается. Для содержимого прочих окон автоматического скрытия паролей нет.

Дополнительные расширения устанавливаются в свой профиль Synaps. После записи манифеста перезапустите его демон, чтобы Synaps перечитал расширения.

```powershell
.\scripts\Enable-Extensions.ps1 -RuntimeDirectory $capriRuntime -Name Axel, Marstek, Messages
& "$capriRuntime\Launch.ps1" -Stop
$env:SYNAPS_BASE_DIR = Join-Path $capriRuntime 'synaps-data'
& "$capriRuntime\synaps\synaps.exe" daemon stop
& "$capriRuntime\Launch.ps1"
```

**Axel.** Установите [Axel](https://github.com/HaseebKhalid1507/axel) в WSL Ubuntu. Мост ищет исполняемый файл `~/.local/share/capri-axel/bin/axel` и использует там отдельную память `brain.r8`. Для чистого профиля пусть Axel создаст новый файл.

**Marstek Monitor.** Должна быть установлена локальная Windows-служба `MarstekMonitor`, которая предоставляет `\\.\pipe\MarstekMonitor.Status`. [Пример настроек](../examples/marstek.example.json) можно скопировать в `config-synaps\marstek.json` и указать свою ёмкость и резерв. `forecast_path` задаёт путь к локальному файлу прогноза Marstek, если нужно брать процент резерва оттуда.

**AJAZZ.** Скопируйте [пример](../examples/ajazz-lighting.example.json) в `config-synaps\ajazz-lighting.json` и установите `enabled` в `true`. Если прошивка возвращает белый при чтении другого базового цвета, укажите `idle_color` в HEX и `idle_color_mode` (`0` или `1` для режима вашей прошивки). Интеграция проверяет USB HID идентификатор устройства.

**Telegram.** Положите Telethon, `qrcode` и Pillow в `pet-runtime\telegram`. Для окна входа запустите `telegram_setup.py` обычным Windows Python с Tkinter и войдите в свои учётные записи. Telegram API ID и hash создаются на [официальном сайте Telegram](https://my.telegram.org/). Результат авторизации шифруется Windows DPAPI. Скопируйте [пример](../examples/message-alerts.example.json) в `config-synaps\message-alerts.json`. `personal` включает личные сообщения, `prefixes` задаёт групповые чаты первой учётной записи по началу названия, `chats` — точные названия для второй, `aliases` — псевдонимы в нижнем регистре. Для уведомлений Telegram Desktop должен создавать системные уведомления Windows.

**Rocket.Chat.** В том же файле вместо `"rocket": null` укажите объект с `command`, `cwd` и, для уведомлений, `user_id`. `command` — список из пути к вашему локальному лаунчеру E2EE MCP и его аргументов. `cwd` можно опустить. Лаунчер должен самостоятельно подставлять локальные данные входа и отдавать MCP JSON-RPC через стандартные потоки. История использует `list_rooms` и `get_messages`, уведомления ещё используют `get_user`. Храните пароль E2EE и токен в конфигурации этого лаунчера.

## Данные профиля

| Данные | Расположение |
| --- | --- |
| Сессии Synaps, авторизация, настройки плагинов | `synaps-data` внутри профиля |
| Настройки Капри, персонаж и список чатов | `config-synaps` |
| История комментариев и авторизация Telegram | `state` |
| Временные файлы и межпроцессные сокеты | `run` |
| Память Axel | `~/.local/share/capri-axel/brain.r8` в WSL |
| Скачанные модели, зависимости и голосовые референсы | `models`, `pet-runtime`, `app\voice` |

Изменения кода храните в Git, а профиль запуска держите в `%LOCALAPPDATA%` или другом каталоге вне репозитория. Для обновления аватара соберите новую версию, завершите Капри через `Launch.ps1 -Stop`, сохраните старый `app\synaps-avatar.exe` и замените его. Патч голоса также обновляет `app\voice\capri-voice` и `app\voice\capri_voice_win.py`. Восстановление этих файлов возвращает предыдущую сборку.

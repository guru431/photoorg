# Запуск photoorg на Debian

Понадобятся Python 3.14 x86-64, ExifTool и отдельный пользователь для службы.
Устанавливайте приложение в каталог, доступный этому пользователю. Храните
SQLite, кэш и резервные копии на локальном диске вне каталога оригиналов.

```sh
sudo apt-get install libimage-exiftool-perl fonts-dejavu-core
python3.14 -m venv .venv
.venv/bin/python -m pip install --require-hashes -r requirements.linux.lock
.venv/bin/python -m pip install -e . --no-deps
umask 077
cp config.example.toml config.toml
```

В `config.toml` укажите свой путь к оригиналам в `[archive].path`, путь к
существующему каталогу превью в `[storage].previews` и
`exiftool_path = "/usr/bin/exiftool"` в `[tools]`. Оригиналы на сетевом томе
должны быть смонтированы до запуска. Инициализируйте каталог и проверьте пути.

```sh
.venv/bin/photoorg init
.venv/bin/photoorg doctor
.venv/bin/photoorg scan
.venv/bin/photoorg thumbnails build
.venv/bin/photoorg serve
```

По умолчанию интерфейс доступен на машине, где запущено приложение, по
временной ссылке из терминала.

## Доступ по HTTPS

Для доступа с других машин используйте выделенное имя хоста и HTTPS-прокси.
Включите `mod_headers` для директивы HSTS в `apache-vhost.conf`. Браузер
получает cookie с `Secure` на HTTPS-входе через Unix-сокет.
Создайте запись пароля командой `.venv/bin/photoorg web password` и
установите выведенное значение в `[web].password_hash`.

```toml
[web]
socket = "/run/photoorg/web.sock"
allowed_hosts = ["photos.example.org"]
password_hash = "вставьте результат команды"
```

Замените `photos.example.org` своим именем хоста. Прокси должен передавать
исходный `Host` и соединяться через Unix-сокет. Пример директив Apache для
своего TLS-vhost приведён в [apache-vhost.conf](apache-vhost.conf). Скопируйте
пример в системный каталог конфигурации Apache и настройте имя, сертификаты и
ограничения доступа для доверенной сети в установленной копии.

Установите [photoorg.socket](photoorg.socket) и
[photoorg.service](photoorg.service) в `/etc/systemd/system/` с режимом `0644`. В установленной
копии service задайте пользователя, рабочий каталог, команду, пути для записи
и точки монтирования. В `ReadWritePaths=` перечислите существующие каталоги,
куда приложению требуется запись, включая внешние превью, если они настроены.
Доступ к сокету получает группа прокси через `SocketGroup=`. Файлы службы
создаются с `UMask=0077`.

```sh
sudo systemctl daemon-reload
sudo systemctl enable --now photoorg.socket
```

Для ручного запуска через Unix-сокет создайте каталог сокета с подходящими
правами доступа. Приложение выставит сокету режим `0660`.

## Обновление

Для установки и обновлений используйте ветку `main`. Храните рабочие TOML-файлы,
конфигурацию Apache, монтирования, учётные данные и unit-файлы с параметрами
конкретного сервера отдельно от Git. Сохраните эти файлы при замене рабочей копии.
Перед обновлением создайте проверенную копию базы через
`.venv/bin/photoorg backup create`. Обновите код и зависимости, остановите
работающие процессы приложения, примените миграции через `.venv/bin/photoorg init`,
перезапустите приложение и выполните `.venv/bin/photoorg doctor`. Используйте
[руководство по эксплуатации](../docs/operations.md) для восстановления из копии.
Команда `.venv/bin/photoorg backup gc` показывает незавершённые копии старше суток.
После проверки списка их можно удалить повторным запуском с `--apply`.

Relay Sync
==========

Sends your AES Scheduler tournament to the Relay dashboard while you run the event.

Setup (once per laptop)
  1. Unzip this folder onto the laptop that runs AES Scheduler.
  2. In Relay, open the event's Settings screen, create the Sync client key, and
     download the config file (connector-config-<event>.ini).
  3. Save that .ini file in this folder, right next to "Relay Sync.exe".
  4. Open the .ini in Notepad and type your AES Scheduler password after
     "password =" under [aes]. Save it.
  5. Open AES Scheduler, then double-click "Relay Sync.exe".

Running without AES Scheduler (Host in Relay)
  Relay Sync can show the event from the event's own file, with AES Scheduler closed.
  1. In AES Scheduler, save the event, then close it.
  2. Copy the event's .vsf file into this folder, next to the .ini file.
     Only one .vsf, and it must be this event's.
  3. Start "Relay Sync.exe", then turn on "Host in Relay" on the event's Settings
     screen in Relay. Relay Sync's window says "HOSTING" with the event name, and
     the line under the switch says which file it is hosting.
  4. To go back to AES, turn the switch off (or remove the file) and open the event
     in AES Scheduler again.
  If Relay Sync won't host the file, its window and the Settings screen say why:
  no file, more than one file, a file for a different event, or a file from a
  newer AES than this Relay Sync opens (download the latest Relay Sync).
  The file stays on this laptop; Relay only gets its name and format.

  Publishing to AES's results site: the first time, Relay Sync asks for your AES
  email and password in its window. It checks them with AES and keeps them on this
  laptop, encrypted for your Windows user. It then publishes the event right away
  and every 3 minutes (change that, or press Publish now, on the Settings screen).
  Press F in Relay Sync's window to forget the saved login, S to sign in again.
  If someone else publishes the event (AES Scheduler's Auto Update), Relay Sync
  stops publishing and the Settings screen says so: turn off Auto Update, then
  press Publish now.

  When hosting stops (switch off, file removed, Relay Sync closed), Relay Sync
  saves "<your file> (Relay latest).vsf" next to your file. Open that one in AES
  Scheduler to carry on there.

  While hosting, enter scores and finishes in Relay as usual. Relay Sync puts
  them into its own copy of the file (in the data folder); your file is never
  changed. Don't edit the event in AES Scheduler meanwhile: if your file changes,
  Relay Sync stops and the Settings screen asks whether to keep Relay's copy or
  start over from your file.

  VolleyStation: if the event's VolleyStation integration is on in AES, Relay
  Sync brings VolleyStation's finished results into its copy every 3 minutes
  (what AES Scheduler's Sync Scores does), so they reach AES's results site with
  the next publish. Only new or changed results are taken.

  Synchronize data: when a club fixes a jersey number or roster in AES
  registration during the event, press Synchronize data on the Host in Relay
  card (what AES Scheduler's Synchronize Data button does). Relay Sync pulls the
  registration data with your AES sign-in and applies roster, name and club
  changes to its copy as a new version; the next publish puts them online. If
  teams were added, dropped or moved, or divisions or event details changed, the
  card shows what would change and waits for Apply or Discard (15 minutes). A
  team already in a pool or bracket is never removed or moved by a sync: the
  card names it so you can deal with it.

Leave the "app" and "data" folders alone. They hold the files Relay Sync needs
and the working files it creates the first time it runs.

Notes
  - Keep only one .ini file in this folder, and at most one .vsf file
    (the "(Relay latest).vsf" files don't count).
  - Upgrading from an older, flat download? Unzip over the old folder or into a new one.
    Your .ini still works. Old working files left next to the program
    (scheduler_file.bin, tournament_data.json, ...) are ignored and can be deleted.
  - "app\aes_config.ini.example" lists every setting.

Build: {BUILD}

# PS5 Watchdog

Watches your PS5 gameplay (through the chiaki-ng window, or later a capture card)
and pings your Monstrix robots when something like a kill popup appears.

## 1. Install (once)
Install Python 3.11+ from python.org (tick "Add Python to PATH"), then in this folder:

    pip install -r requirements.txt

## 2. Point it at your robots
In `config.json`, replace `http://10.0.0.XXX/kill` with the URL your ESP32 server
uses to play an animation. Add your wife's robot as a second URL in the `urls` list.
Test it without playing anything:

    python watchdog.py --fire kill

## 3. Make your own templates
Start chiaki-ng streaming (fullscreen on the laptop works best), then:

    python make_template.py victory --game Fortnite

(Use a new event name: `kill` is already the Fortnite counter.)

Play until the kill popup is on screen, press SPACE, and draw:
1. a box around the part that always looks the same (an icon or fixed word, not a name), then ENTER
2. the area where it can appear, then ENTER (or just ENTER for an automatic area)

Add `--game Fortnite` to tie the event to one game. It then only runs while your
Monstrix reports you playing a game whose name contains that word, so a Fortnite
template can't misfire in GTA. Events without `games` run in every game.

Tip: press S during the preview to save frames to `snapshots/`, then make the
template later with `python make_template.py victory --image snapshots/<file>.png`.

## 4. Test and tune

    python watchdog.py --debug --dry-run

The preview shows each watch area and its live score (1.00 = perfect match).
- Missed kills: lower `threshold` (try 0.7).
- False triggers: raise `threshold` or make the template box tighter.
- Double triggers: raise `cooldown_s`.
Put the preview window beside chiaki-ng, not on top of it, since the script reads the screen.
Add `--save-hits` to keep a screenshot of every trigger.

When it looks right, run it for real:

    python watchdog.py

## Games
`config.json` has a section per game under `"games"`. Each section says which PSN
game title it belongs to (`"match"`) and lists its own events and templates, so
only the game you're playing is measured against its own screens. Template images
for a new game go in their own folder, e.g. `templates/marvel_rivals/`.

To add a game: copy a section, change `"name"` and `"match"` to the game's title as
your Monstrix shows it, and give it its own events.

Event names can repeat between games. To fire one by hand, use the game's key when
it's ambiguous: `python watchdog.py --fire marvel_rivals.kill`.

## Marvel Rivals (ready to use)
- `kill`: a single KO banner on the right ("KO"). Plays Excited (`k=7`).
- `multikill`: "DOUBLE!", "TRIPLE!", "QUAD!", "PENTA!" or "HEXA!". Plays Combo (`k=Y`).
  Both match the banner *text*, which looks the same for every hero even though the
  banner colour and emblem change, and a multi-kill banner never counts as a "KO".
- `death`: "SPECTATING" with the respawn countdown at the top left. Plays Fuming (`k=G`).
- `ult_ready`: the ultimate box at the bottom right turns yellow. Plays Ultimate
  Ready (`k=U`).
- `ult_used`: the box goes from yellow back to charging (the "%" returns). Plays
  Hero Mode (`k=M`). Being stunned/swallowed (red box with a crossed circle) or
  dying with the ult ready keeps the last state, so it doesn't count as using it.

## Fortnite (ready to use)
`config.json` comes with these Fortnite events, made from real PS5 clips:
- `kill`: watches the elimination counter (the number beside the skull at the top
  right) and fires when it goes up. Only the bright digit shapes are compared and a
  change has to hold for 0.4 s, so scenery and name tags sliding past don't count.
  When it drops back to 0 for a new match, it's ignored.
  It also needs an "ELIMINATION!" banner from up to 8 s before the change to 2 s after
  it (the counter can be slow to read on busy backgrounds), and each banner confirms
  only one kill. So the counter of a player you're spectating, or your killer's on
  the death screen, doesn't count.
- `knock`: matches the "KNOCKED!" banner in the middle of the screen.
- `damage_shield` / `damage_health`: the shield (blue) or health (green) bar at the
  bottom left drops. They share a 2 s cooldown (`"group": "damage"`), so one hit to
  both bars, or a burst of gunfire, is one reaction.
- `loss`: the "YOU PLACED #…" banner after you're eliminated (any placement).
  Plays Fuming (`k=G`); `GG` (`k=e`) is free for a future "Victory Royale" event.
- `heal_shield` / `heal_health`: a bar rises steadily (potions, medkits). One
  reaction per heal. Rises right after damage (the bar flickers when hit) don't count.

The bars are only read while their icons (shield and "+") are visible, so the map,
menus and the death screen don't look like damage, and bleeding out while knocked
(the "+" turns into an X) is ignored.

These only run while your Monstrix reports you playing Fortnite. Change the robot
animation with the `k=` value in each event's URL.

Knocks only happen in duos/trios/squads, so `knock` never fires in solo.

## Test on a video clip
Save a PS5 capture (Create button > save recent gameplay) into this folder, then:

    python watchdog.py --video myclip.mp4 --game "Marvel Rivals" --save-hits

`--game` picks which game's events to test (otherwise every game's events run).

It lists every event it finds with the time in the clip, saves a screenshot of each
to `hits/`, and never contacts the robots. Add `--debug` to watch it play.

`--save-hits` also works live (`python watchdog.py --save-hits`). Every event, every
kill the counter saw but couldn't confirm (`kill_ignored`) and every reconnect gets a
folder in `hits/` with the moment and the 4 seconds before it.
Screenshots are saved as JPGs, and the `hits/` folder is kept under 300 MB by removing
the oldest saves first (change it with `"save_hits_max_mb"` in config.json). If a save
fails, for example because the disk is full, the watchdog says so once, stops saving and
keeps detecting.

## Auto-connect chiaki-ng
The watchdog can start chiaki-ng by itself when your Monstrix reports you online on
your PS5 (it reads `http://monstrix.local/status`) and reconnect if the stream drops.
It never closes chiaki-ng while the PS5 is on: closing the stream leaves the watcher
account signed in on the console, and the PS5 refuses new connections until the
watcher is logged out (PS button > watcher's profile > Log Out) or the PS5 goes to
rest. If the PS5 keeps refusing, the log says so and it retries every minute.
It waits `wait_after_sign_in_s` (15 s) after PSN reports you online, because a
stream started while the PS5 is still finishing your sign-in gets dropped; a failed
attempt is retried after `retry_after_s` (10 s).
Before connecting it asks the PS5 directly whether it's on (the laptop must reach
it, e.g. ethernet to the same switch), so it never wakes a PS5 you put in rest mode.
Settings are under `autoconnect` in `config.json`:
- `profile`: the chiaki-ng profile signed in as the watcher account (`Watchdog`)
- `console_nickname` / `console_host`: your PS5's name and address as chiaki-ng shows them
- `chiaki_exe`: where chiaki-ng is installed
- `extra_args`: e.g. `["--zoom"]` for fullscreen
- `close_after_offline_s`: `0` (default) leaves chiaki-ng open after you go offline
- `hide_window`: `true` keeps the chiaki-ng the watchdog starts out of sight: its window
  is moved just off your screens (it keeps playing there, so it can still be watched)
  and its taskbar button is removed. `python watchdog.py --show-chiaki` brings it back,
  `--hide-chiaki` hides it again.
- `mute`: `true` mutes the chiaki-ng the watchdog starts (in the Windows volume mixer;
  needs `pip install pycaw`). A chiaki-ng you open yourself keeps its sound.

Test it on its own (no templates needed):

    python watchdog.py --connect-only

Close any chiaki-ng window you opened yourself first. PSN can take up to a minute
to notice you signed in, so the stream starts shortly after you sign in.

## Run it in the background
Once everything works, let Windows start it for you:

    python watchdog.py --install

That starts the watchdog now with no window, and again every time you sign in to
Windows (a "PS5 Watchdog" shortcut in your Startup folder). It uses the settings in
`config.json`; check `logs/watchdog.log` to see what it's doing.

    python watchdog.py --stop        # stop the background watchdog
    python watchdog.py --uninstall   # don't start it at sign-in any more

After changing the code or config.json, run `--stop` and then `--install` to restart it.
Running `python watchdog.py` while the background one is running just exits, so stop
it first when you want to test with `--debug` or `--save-hits`.

## Notes
- Everything is also written to `logs/watchdog.log`, so you can check what happened
  when it runs in the background.
- Only one watchdog runs per config file; starting a second copy just exits.
- The watchdog captures the chiaki-ng window itself, so it can be covered by other
  windows or pushed partly off-screen. It can't be minimized (Windows stops drawing
  minimized windows). Black bars around the picture are cut off automatically.
- If chiaki-ng's picture glitches (dark reds/blues with no green, or almost black with
  no text), the watchdog closes chiaki-ng and reconnects: after 4 s of the colour
  glitch (`reconnect_on_bad_video_s`, 0 = off) or 15 s of near-black
  (`reconnect_on_dark_video_s`). At most once a minute and 3 times in 10 minutes;
  after that it tells you to switch chiaki-ng's hardware decoder to "none".
  This needs the full watchdog running (not `--connect-only`), since it reads the picture.
- Check which capture method works on your PC: start chiaki-ng streaming, put another
  window over it, then run `python watchdog.py --capture-test` and look at the
  pictures it saves in `snapshots/`. If one works best, set `"capture_method"` in
  `config.json` to `"wgc"`, `"printwindow"` or `"screen"` (default `"auto"`).
- If the video goes away, the script waits and picks up again by itself.
- Capture card later: set `"source": "capture_card"` and `capture_card_index`
  (try 0, 1 or 2). Make new templates from the card's picture.
- You can add more events (match win, death, etc.) as extra entries in `events`.

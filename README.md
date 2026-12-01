# grima-bot

An independent fork of [Saruman](https://github.com/Baviaan/lotro), adding shared
event forums, chronological cluster creation panels, cross-server `mirrorkey:`
synchronization, and Vanguard Raid Planner integration. Upstream authorship and
GPL-3.0 licensing are preserved.

## Quick Setup & Operations

- **Server setup (`/setup`)** and **paged settings (`/settings`)**: `/setup` runs the full permission smoke test from slash parameters (forums, push/pull channels, panels, voice, roles, calendar/RSS). `/settings` opens a private multi-page editor prefilled from saved configuration; saving runs the same smoke test and only reposts cluster panels when the panel channel changes.
- **Event description template (`/settings` or `/setup`)**: On `/settings` page 5, use **Set description template…** with a Discord message link (see the placeholder example on that page). Optional on `/setup`: `description_message_link`. Per-event Aim text still comes from event creation; the template sits between Aim and the kin invite block.
- **In-Discord Setup Guide (`/help`)**: Displays step-by-step instructions for setting up raid forums, announcement push/pull sync, and class/role channels.
- **Pi Deployment (`./deploy.sh`)**: See [DEPLOYMENT.md](DEPLOYMENT.md) for testing, building, and deploying container releases to a 64-bit Raspberry Pi.

**Retention change:** shared forum events and their roster records are retained
after closing, and the roster is shared with linked servers. The upstream policy
below describes the original service and ordinary events; operators of this
branch must provide their own deployment-specific notice.

## Introduction
This is a discord bot aimed at making it easy to schedule raids in a discord server. It is developed for LotRO but could work for any game if you edit the class names in the config file.

When a raid command is called the bot will create an embed specifying the raid time formatted in the local time for everyone looking at it.
The bot will add class buttons to this embed for users to interact with.
When a user clicks on a class button it will update the embed, listing the user's discord nickname and available classes.
Moreover it will add tools, pickaxe, check mark and cross mark buttons.
A user can sign up with all his (previously used) classes by clicking the green check mark and cancel his sign up by clicking the red cross mark.
One can reset the classes for the green check mark sign up via the `/remove_roles` command.
The tools emoji can only be used by raid leaders to update the raid description, name, tier and time.
The pickaxe emoji can be used by raid leaders to pick people for the raid from available sign ups.

![Screenshot](./screenshots/raid.png)

If you would like to use the public bot please join our
[discord server](https://discord.gg/5YqSzuV)
to find the bot invite link.

If you would like to host your own instance, consult the self-hosting section below.

## Terms of Service
Effective: 27 May 2022

Last Updated: 27 April 2022

**By interacting with the application and using this service, you accept and agree to be bound by the terms and provisions of this agreement.**

We also have a Privacy Policy that applies to your use of our service and is incorporated into these terms.

The service is provided for free and may be terminated without notice.
Use of the service is at your own risk and we will not be responsible for any inconvenience caused by malfunction, outage or termination of the service.

You agree not to misuse or abuse the service.
Examples include, but are not limited to, spamming the service with interactions or submitting interactions containing inappropriate or offensive language.
We reserve the right to restrict your access to the service, without cause or notice, at our sole discretion.

We reserve the right to modify these conditions as we see fit and your continued usage of the service will signify your acceptance of any adjustments to these terms and provisions.
Any changes in your favour will take effect immediately and any other changes will take effect 30 days after publishing the updated Terms of Service.
For your convenience, a notification of changes will be posted to the application's official support server on Discord.

## Privacy Policy
Effective: 20 December 2022

Last Updated: 20 November 2022

This Privacy Policy explains how we collect, use, store, protect, and share your personal information through our services.

We care about privacy and try to limit the data we collect as much as possible.
Some information is required for core functionality and some information is optional for your convenience.
We describe our data collection more in detail below.
We do not sell your data.

**Data collection**

When you sign up for an event the service stores the time, your discord id, discord nickname and the class(es) you sign up with.
This data is collected to provide the core functionality of the service and is automatically deleted two hours after the scheduled event started, or immediately if you cancel your sign up for the event.

Optionally, you may submit your preferred time zone to the service, it will be stored alongside your discord id such that the service parses your commands in your preferred time zone without having to include the time zone for each command.
You can reset your time zone back to the default at any time using the same command.
If for any reason the service becomes permanently unavailable to users, we will delete all time zone data for you.

You can also store a specialization for your classes, this will be associated with your discord id.
While you can reset your specialization for a class, this does not delete your discord id from the database as there is one database row for all classes, thus your discord id may be used for another class as well.
There is currently no routine running to delete discord ids that have no specialization associated with them anymore for any class.
Please reach out to us in our official support server to have this data deleted.

**Data Protection**

All data submitted to us is transmitted via discord and thus should be considered public as it is not end to end encrypted.

**Data location**

Our servers are based in the U.S. and your data will be stored there.

**Exercising your rights**

You can delete data held about you yourself as described in the "Data collection" section.
If you encounter a problem, reach out to us in our official support server.

**Changes to this Privacy Policy**

We will update this Privacy Policy from time to time.
Any changes in your favour will take effect immediately and any other changes will take effect 30 days after publishing the updated Privacy Policy.
For your convenience, a notification of changes will be posted to the application's official support server on Discord.
If changes are significant we will provide a more prominent notice such as an announcement.


## Self-hosting

Prerequisites:\
python >= 3.12\
Check the requirements.txt file for required libraries.\
You can get all of them with: `python3 -m pip install -U -r requirements.txt`, assuming requirements.txt is in your current directory.

See details further below how to specify your configuration file and then simply run with `python3 main.py`

------------------------------------

You will need to make a copy of the 'example-config.json' file, name it 'config.json' and specify your configuration values.
(Windows might complain it doesn't know how to open json files, but simply select to open it with notepad and it'll work fine.)
See below for a guide how to create a discord bot.

Config file values:\
BOT_TOKEN: Your discord's bot token (this is not the client secret).\
CLASSES: The classes in your game. Note your discord server must have custom emojis named exactly the same. Emojis for LotRO are included, you can upload these to your discord server.\
LANGUAGE: The language of the bot. Currently only English "en" and French "fr" are supported.\
LINEUP: A sequence of zeroes and ones indicating for each slot whether the class should be present, in the order as specified under CLASSES. This will **ABSOLUTELY BREAK THE UI** if you specify too many ones. Please contain yourself.\
SERVER_TZ: The raid time in the header of the embed will be posted in this time zone. (Requires TZ database name.)\

See [es/messages.po](./source/locale/es/LC_MESSAGES/messages.po) if you wish to help translate to Spanish.
An example config file has been included for English and French.
**If language is not set to "en", the language binary file needs to be generated by running `msgfmt.py` using `messages.po` as input to create a file `messages.mo`.**

------------------------------------

See this link how to create a bot user on discord, obtain your bot token and invite the bot to your server:
https://discordpy.readthedocs.io/en/latest/discord.html#

Please ensure the bot has the correct permissions: 268453888.

(Manage roles, send messages, embed links.)

Please note the bot will automatically shut down if it is not in any discord servers.

------------------------------------

Any questions please ask in our discord server, invite code: `dGcBzPN`\
You can paste the code directly in the discord app when clicking the join server button.

------------------------------------

## Command overview

### Configuration commands
| Command | Requirement | Example | Notes |
| ------- |:-----------:| ------- | ----- |
| **/leader** \<role\>| Admin | /leader Officer | Specify "Raid Leader" role. Raid leaders can edit raids posted by others. |
| **/time_zones server** \<timezone\> | Admin | /time_zones server europe/paris | Set to US Eastern by default. This timezone is the default timezone for interpretation of raid commands. |
| **/kin** \<role\> \<icon\> | Admin | /kin Kin &#x1F46A; | Specify "kin" role. If specified, kin members will be marked on the sign up sheet with the icon. |
| **/rss on/off** | Admin | /rss on | Post LotRO announcements to this channel. |

### Scheduling commands

| Command | Example | Notes |
| ------- | ------- | ----- |
| **/calendar channel** | /calendar channel | Provides an overview of all scheduled runs for the upcoming week, with direct links to the raid posts. This command will only have to be run once as the calendar will automatically populate with new runs. |
| **/calendar discord** | /calendar discord | Adds each run as guild scheduled event to discord's built-in calendar. |
| **/\<raid_name\>** \<tier\> \<time\> \[aim\] | /rem t2 tomorrow 8pm, /ad t3 friday 8pm | Fastest way to schedule a raid. Optional aim argument to describe your aim for the event |
| **/custom** \<name\> \<time\> \[tier\] \[aim\] | /custom my big event friday 8pm | Schedules a custom event. Tier and aim arguments are optional. |
| **/creep** \<time\> \[aim\] | /creep Saturday 20:00 | Schedules a creep event. Aim argument is optional. |
| **/list_players** | /list_players | Lists the signed up players for a raid in order of sign up time. |

### User specific commands
| Command | Example | Notes |
| ------- | ------- | ----- |
| **/remove_roles** | /remove_roles | Removes the class roles you have. |
| **/specs** \<class\> \<spec\> | /specs captain yellow | Sets your specialization for a class. |
| **/time_zones personal** \<timezone\> | /time_zones personal europe/london | Set to server time by default. This timezone is used to interpret *your* raid commands. |

### Info commands

| Command | Notes |
| ------- | ----- |
| **/server_time** | Returns the current server time. |
| **/events** | Returns the upcoming official LotRO events. |
| **/about** | Shows some basic information about the bot. |
| **/loot** \<chest\> \[class\] \[level\] \[tracery\] | Displays the possible loot for any chest in LotRO. Defaults to loot for a cap level captain without expanding the tracery list, but can be overwritten by the optional arguments. |

### Miscellaneous commands
| Command | Notes |
| ------- | ----- |
| **/privacy** | Displays information on data collection and retention. |
| **/welcome** | Resends the welcome message. |

## Open signups in Vanguard

Use the **Vanguard** event button or `/planner-export` in an event thread.
Grima replies privately with a compressed signup snapshot link. Opening it
loads the roster automatically at https://nayberhq.github.io/vanguard-raid-planner/.
The planner Import tab also accepts snapshot URLs and can restore the plan
that was open before import. Large rosters fall back to an attached Session JSON.
Links contain signup data and should be kept private. After generating teams,
use **Return plan to Grima**, or export Session JSON for `/planner-import`.

### Cross-repository regression test

CI checks out Vanguard `main` and runs Grima’s tests against its real decoder,
session loader, team generator, and return-code encoder. The round trip verifies
Discord IDs, Unicode names, tier-specific specs, event identity, and fellowship
groups. It runs on pushes and pull requests to `main` and before release images
are built. Locally, set `VANGUARD_PLANNER_PATH=/path/to/vanguard-raid-planner`
when running `python3 -m unittest discover -s tests`. Without that checkout the
integration test explicitly skips locally; missing CI configuration fails.

### Compact signup links (GS1)

Fresh Grima exports use a versioned binary payload, compressed with zlib and
encoded as base64url in `#grima=`. IDs use unsigned 64-bit little-endian bytes;
UTF-8 strings have unsigned LEB128 byte lengths. The payload is `GS1`, event ID,
raid size (LEB128), duration in seconds (LEB128), title, player count (LEB128),
then each player's ID, clean name, class/spec mask (LEB128), and a priority byte
(0 or 1). Bit positions are frozen in SIGNUP_CHOICES / grimaSignupChoices; changes
require a new protocol version. Roles and fresh-session defaults are reconstructed.
Names never include custom Discord emoji; network kin markers become priority.

The decoder retains support for older compressed JSON URLs. Saved plans with
custom settings continue using full JSON; compact encoding is only for fresh
signups. Tests exercise 200 signups with every supported class/spec. Random
12-character names produced 5,488-character links; 32-character names produced
9,707 characters. Browser decoder limit: 20,000 token characters, 2 MB inflated.
Discord links retain their smaller transport limits; oversized rosters receive
Session JSON plus planner-link.txt containing the complete URL when it fits.

### Event controls and planned roster cards

The leader row is Settings, Raid Import, and Plan, plus Poll when the event can
still become a poll. Settings and Raid Import require the configured
raid-leader role in the event’s source server, including on mirrored posts.
Organizer/admin status alone does not grant these controls; settings and import
modals recheck the role when submitted. The signup row is ✅ and ❌. Plan is
available to participants. The two utility rows are consecutive, followed by three class rows.
Plan and Raid Import use blue buttons. Plan replies with the planner
link because Discord direct-link buttons cannot have a colored background.
The calendar message in a text channel has an Activity button for raid leaders.
Discord cannot open an Activity from a forum post, so the event post does not have one.

### In-Discord planner

The calendar Activity button opens Vanguard inside Discord. The planner page asks Grima for the scheduled raids, and Publish writes the plan back. Set these in the private config, not in git:

- `ACTIVITY_CLIENT_SECRET`: the Discord application’s OAuth client secret.
- `ACTIVITY_CLIENT_ID`: optional; defaults to the bot’s application id.
- `ACTIVITY_TUNNEL_TOKEN`: a Cloudflare tunnel token whose public hostname points at `http://127.0.0.1:8787`.

On the Discord application, enable Activities, set the Entry Point command handler to the app, and map the activity root to the planner host and `/api` to the tunnel hostname. The planner itself has to be served from the root of that host. The API listens on port 8787 inside the bot container, published only on the Pi’s loopback. Without the secret, the button can still launch Discord, but the planner has no roster to load.
Grima does not add signups to the event thread; members follow it themselves.
The roster-edit button is removed; use Vanguard and Raid Import to edit plans.

Each planned run is delivered as one embed card, containing all fellowship
groups, class/spec icons and role symbols. Separate runs use separate cards.
Withdrawn players/classes remain flagged. Existing per-group posts are updated
and surplus messages removed during roster sync after the bot is restarted.

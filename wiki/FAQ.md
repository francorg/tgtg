## 1. I am getting Error 403 all the time

### Cause

HTTP 403 means the API or its bot protection rejected the request.
An outdated Android user agent or a stale DataDome cookie can cause this even
when the account credentials are valid. A high request rate can also cause it.
Since tools like this scanner violate the terms and conditions of TGTG
they try to detect the corresponding request patterns and block them.
An HTTP 403 alone does not establish that the account or IP is banned.

### Possible Solutions

1. Make sure you are using the latest version of the tgtg-scanner.
   The scanner uses the discovered app version with a current Android device profile,
   keeps DataDome cookies in the session cookie jar, and uses replacement cookies
   on the upstream client's single retry. Older clients could keep sending a stale
   explicit Cookie header instead.
   See the [upstream user-agent discussion](https://github.com/ahivert/tgtg-python/issues/396).
   If you configured `UserAgent` / `TGTG_USER_AGENT`, check that override as well;
   an explicit override takes precedence over the scanner's default.
2. Increase the sleepTime (`config.ini`) or `SLEEP_TIME` (environment variable) between API requests.
3. Make sure you don't run multiple instances of the tgtg-scanner at the same time.
4. Try using a different IP. Most ISP provide a new IP when you reconnect your internet connection.
5. Wait some time. In most cases the error disappears after 24h.

## 2. How do I set up the tgtg-scanner in the Synology DSM Docker app?

Create the container as described in the official documentation
[Creating a Container](https://kb.synology.com/en-us/DSM/help/Docker/docker_container?version=7).
Set up the environment as described in the `docker-compose.yml`.
You don't have to set up any volumes.
The container will create a volume for persistent storage of your tgtg credentials by itself.

If you see the error `ERROR SAVING CREDENTIALS! - [ERRNO 13]` in your log
([#310](https://github.com/Der-Henning/tgtg/issues/310)),
the scanner has no permission to write the token files into the `/token` directory.
To fix the permission run `chown 1001:1001 /volume1/docker/tgtg/tokens` on your Synology.
You may need to adjust the path according to your setup.

## 3. How do I create a Telegram Bot?

You can create a new bot using @BotFather.
Simply start a conversation with @BotFather and send `/newbot`.
You will receive an API token for the bot. Enter this token in your config.
On the next start, the scanner will help you obtain the chat_id.

For more information about the @BotFather please refer to the official documentation:
<https://core.telegram.org/bots#6-botfather>

## 4. How does the reservation feature work?

Currently, the reservation feature only works with the Telegram bot included in the Telegram notifier.
At the moment the bot cannot buy a Magic Bag.
It can only reserve a Magic Bag and hold it for up to 5 minutes.
After this time or when you cancel the reservation the bag will be available again.

To buy the Magic Bag you have to cancel the reservation with the Telegram bot, which makes the item available again.
Now you can click and buy it in the official Too Good To Go app.

The bot implements the following commands:

- `/reserve`: Lists all your favorite Magic Bags and currently available amount.
  Click on an item to reserve it as soon as it becomes available.
  To reserve several Magic Bags from the same store at once click several times on the same item.
  For each time you click on the item, an additional Magic Bag will be added.
- `/reserveall`: Creates reservations for all your favorite Magic Bags at once.
  The same as clicking manually on each item in the `/reserve` menu.
  If such a reservation already exists, an additional Magic Bag will be added to it.
- `/reservations`: Lists all active reservations in your queue. Click on a reservation to cancel it with all Magic Bags included.
- `/orders`: Lists all currently active orders that are active for up to 5 minutes.
  Click on an order to cancel it and release the item to buy it in the official Too Good To Go app.
- `/cancelallreservations`: Cancels all reservations created in the `/reserve` or `/reserveall` menus.
  The same as clicking manually on each reservation in the `/reservations` menu.
- `/cancelallorders`: Cancels all active orders visible in the `/orders` menu.
  The same as clicking on each order in the `/orders` menu.
- `/cancelall`: Cancels all reservations and active orders. The same as doing `/cancelallreservations` and `/cancelallorders` at once.

When bags become available, it will reserve as many bags as you have in your queue in one order.
If there are fewer available bags than you have in your queue it will reserve all available bags.
If Too Good To Go rejects the order with `INSUFFICIENT_STOCK` (some bags were sold in the meantime)
or `OVER_USER_WINDOW_LIMIT` (the store limits the bags per customer),
it retries right away with one bag less until an order succeeds, instead of waiting for the next scan.
The reservation will remain active with the remaining bags that haven't been reserved yet.
If the order fails for another reason (e.g. sold out, HTTP 403 or a rate limit),
the reservation amount will remain the same and the scanner tries again on the next scan.

Reservations are only kept in memory.
They are lost when the scanner restarts, so you need to create them again after a restart.
The same goes for the list of active orders: orders placed before a restart stay reserved
in your Too Good To Go account until they expire, but they no longer show up in `/orders`.

### Reserve button on notifications

When a notification reports available Magic Bags, it carries a "Reserve N" button, where N is the amount available.
Clicking it immediately orders all N bags, without waiting for the next scan.
If Too Good To Go rejects the order because the stock changed or the store limits the bags per customer,
the bot retries with one bag less until an order succeeds, the same as for queued reservations.
It stops right away on any other error, such as sold out, an HTTP 403 block or a rate limit.
Tapping the button again on the same notification doesn't place a second order,
unless the first order failed.
The order is held for 5 minutes and can be cancelled with `/orders` or `/cancelallorders`.
After a successful order the button is removed from the message.
Only the chats listed in `ChatIDs` can use the button.
To hide the button, set `ReserveButton = false` in the `[TELEGRAM]` section of `config.ini`
or the environment variable `TELEGRAM_RESERVE_BUTTON=false`.

### Reserve on startup

With the `ReserveItems` option (`RESERVE_ITEMS` as environment variable) the scanner creates reservations right after it logged in to Too Good To Go.
This is the same as clicking on the item in the `/reserve` menu, e.g.

```ini
[MAIN]
ReserveItems = 1234567:2, 2345678, 3456789:2:3
```

reserves 2 bags of item `1234567`, 1 bag of item `2345678` (the amount defaults to 1)
and 2 bags of item `3456789` for 3 cycles (see [Reserve again after release](#reserve-again-after-release)).
The bags are ordered as soon as they are available.
Items that are not in your favorites are scanned in addition.
Unknown item IDs are logged and skipped.
The Telegram bot sends one message listing the reservations that were created.
Other notifiers do not send anything for reservations.
As with a manual reservation, they stay queued until you cancel them, e.g. with `/cancelallreservations`.

### Reserve again after release

Too Good To Go holds an unpaid reservation for a few minutes (up to 5) and then releases the bags.
With `ReserveCycles` (`RESERVE_CYCLES` as environment variable) the scanner reserves the same bags again after they are released,
until they have been reserved the given number of times. The default `1` reserves them once.

```ini
[MAIN]
ReserveCycles = 2
```

This applies to the `/reserve` and `/reserveall` menus, the Reserve button and `ReserveItems`.
A third value in `ReserveItems` (`item_id:amount:cycles`) overrides `ReserveCycles` for that item.

After the first order of a cycle, the scanner waits until the available bags of the item go up by at least the amount
of that order from one scan to the next, which means the reservation has been released.
Then the next cycle starts in the same scan and tries to reserve the full amount again.
For example, with 2 bags for 2 cycles: 5 bags come out, the scanner reserves 2 and 3 are left.
When the 2 bags are released and the available bags go from 3 to 5, it reserves 2 bags again, and then it is done.

- Paid bags are not released, so they are not reserved again.
- If fewer bags can be ordered, the missing bags are only looked for until the cycle ends:
  the next cycle tries to reserve the full amount again, and after the last cycle the reservation is removed.
  So with 3 bags for 3 cycles there are at most 3 cycles, even if the store has fewer bags.
- Bags ordered in a scan are deducted from the available bags for other reservations of the same item in that scan,
  and after `SOLD_OUT` no other order for that item is sent in that scan.
- TGTG may still list the reserved bags for a minute or so after the order, so the increase is counted
  from the first scan after the order, not from the bags left right after it.
  This needs a scan interval shorter than the time TGTG holds a reservation (about 4 minutes).
- If the bags are released and someone else buys some in the same interval between two scans, the increase is too small
  and the next cycle waits for the next large enough increase.
- If the store adds at least as many bags as you reserved while you still hold yours, they are reserved again too early.
- Reservations that wait for their bags to be released are marked with ⏸ in `/reservations`.
  Cancelling an order in `/orders` also stops its cycles.
- The Telegram messages show bags (`b`) and cycles (`c`) in short form: `3b × 3c × Bakery` on startup and in `/reservations`,
  `3b × 2/3c × Bakery reserved for 5 minutes` with the current cycle when bags are reserved.
  With a single cycle the messages are unchanged.

**Important!**
Certain stores may have a maximum limit on bags per customer.
The scanner reserves as many bags as the limit allows and keeps the rest in your queue.
Once you have reached the limit, the remaining reservation will keep failing with this log message
(until canceled with `/reservations` or `/cancelallreservations`):

```text
WARNING  Order failed: ('OVER_USER_WINDOW_LIMIT', b'{"state":"OVER_USER_WINDOW_LIMIT"}')
```

## 5. Docker compose files

Using Docker compose or Portainer special characters (`$`, `{}`, ...) in environment variables need to be escaped.

Working example `TELEGRAM_BODY` using variables:

```yaml
- 'TELEGRAM_BODY=*$${{display_name}}*\n*Pickup*: $${{pickupdate}}\n*Order*: $${{link}}'
```

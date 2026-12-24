# Staging test plan: how replaced orders behave

Bots that walk a price or move a stop replace orders all day. If the kit follows the wrong order id after a replace, the bot loses sight of a live order. This plan confirms on Public's staging what the kit relies on. One engineer can run it in regular market hours.

## What is known already

Responses recorded on staging in November and December 2026 show:

| Question | Answer |
|---|---|
| Does a replaced order get a new id? | No. It keeps its id and takes the new terms. This held for equity, option and multi-leg orders, and for exits. |
| Can the original id still cancel it? | Yes, for equity stops, multi-leg orders and exits. |
| What does `requestId` do? | It identifies the request. The same id with the same terms changes nothing. The same id with other terms is refused (400, code 163). |
| Does a moved exit stay in its bracket? | Yes, when the entry had one exit (`OTO`). |
| Can one exit be moved when the bracket has two? | No. Every attempt got a 400 (code 101 for equity, 157 for options), and the exit kept its old price. |
| How does a `DAY` order in an option that expires today read back? | As `GTD`, ending that afternoon (3:31 p.m. ET for SPY). The kit treats the two as the same. |
| How does a multi-leg order read back? | As one order on the underlying: type `MULTI_LEG_INSTRUMENT`, side `BUY`, quantity in spreads, and a negative limit price for a credit. |

**The first two answers differ from Public's API docs**, which call `requestId` the id of the new order. The kit follows whichever id Public returns, so it works either way.

## What this run settles

| Check | Order placed | Still unknown |
|---|---|---|
| `equity` | Buy 1 share at half the price | Can the same order be replaced twice? Does the request id exist as an order? |
| `option` | Buy 1 call at $0.05 | The same, and can the quantity change? |
| `spread` | 2 call spreads at $0.05 | The same, and how a quantity above 1 reads back |
| `ratio` | One 1x2 call spread at $0.05 | The same, and how a leg ratio above 1 reads back |
| `same-day` | Buy 1 call that expires today at $0.05 | The same, for an order that Public turns from `DAY` into `GTD` |
| `oto` | **Buys 1 share**, with a stop attached | Can the stop be moved a second time? |
| `bracket` | **Buys 1 share**, with a target and a stop | Is moving either exit still refused? |

## Before you start

- [ ] A staging API key, and a staging account with permission for option spreads and a few hundred dollars of buying power
- [ ] No open orders in the test stock (`F` unless you pass `--equity`), and no other bot or person trading the account during the run
- [ ] Regular market hours, because `oto` and `bracket` need a fill. Finish before 3 p.m. ET, because orders in options that expire today are cut off in the last hour.
- [ ] Python 3.10 or later, and the kit installed: `pip install -e .`

## Run it

Set the connection. The script refuses a host without "staging" in its name.

```bash
export STAGING_API_SECRET_KEY="..." STAGING_BASE_URL="https://..." STAGING_ACCOUNT_ID="..."
```

See the plan without sending anything:

```bash
python staging/check_replace_behaviour.py
```

Start with one order that can't fill:

```bash
python staging/check_replace_behaviour.py --allow-orders --only equity
```

If that ends clean, run everything:

```bash
python staging/check_replace_behaviour.py --allow-orders
```

The script cancels every order it placed and sells the shares it bought, also after an error or Ctrl-C. If it can't be sure, for example because a test order filled or an exit won't cancel, it doesn't guess: it lists what is left and stops.

## Read the result

| Verdict | Meaning |
|---|---|
| `as before` | Same as recorded in 2026 |
| `NEW` | Answers something that was unknown |
| `CHANGED` | Staging behaves differently now: see the next table |
| `NO ANSWER` | The check was skipped or stopped early. The lines above the results say why. |

- [ ] The exit code is not 3, and no line says `CLEAN UP BY HAND`
- [ ] The account shows no open orders and no extra shares from the run
- [ ] `staging-results.json` is attached to the internal ticket, **not to this public repo**. It holds raw responses with order ids. The account id and headers are left out.

## What to do with the answers

| If this happens | Then |
|---|---|
| The replace answers with a new id, or the request id exists as an order | The kit handles it. Update `README.md`, `MIGRATION_MAP.md` and the mock's default (`replace_creates_order`). |
| The quantity change is refused | Nothing is unsafe. Add to the docs that a bot must cancel and place again to change the quantity. |
| The second replace is refused | Price-walking bots need cancel-then-place after the first step. Change the guard before release. |
| Cancel by the original id fails | Stop. Bots could not cancel a replaced order. Raise it with the API team. |
| A stop no longer shows its bracket id after a move | Stop. The other exit might not cancel when this one fills. Don't let bots move exits. |
| Moving one of two exits is accepted now | Drop the advice to use `OTO` for bots that trail a stop, after checking that both exits still belong to the bracket. |
| Leg ratios or quantity read back differently from what was sent | The guard compares these to decide how to replace. Fix the comparison before release. |

## Questions for the API team

1. **Is keeping the order id the intended behaviour, and does production do the same?** This run can't show that.
2. If so, can the docs for `requestId` change? They now say "Id of the new order".
3. Is refusing to move one of two bracket exits intended? If so, how should a client trail a stop that has a target next to it?

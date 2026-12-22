---
name: why
description: Explain the model-router's last routing decision (where the previous request ran, on which agent and model, and the rule that decided it) and record a correction when the user says it should have gone elsewhere. Use when the user asks why something was or was not delegated, or says a routing choice was wrong.
---

# Why was it routed that way?

Look at the user's previous request in this conversation, or the one named in `$ARGUMENTS`, and answer in at most five lines:

1. **What happened**: where the work ran (here, or which agent on which model) and, if it ran here, how many command or MCP calls it took.
2. **The rule**: the one sentence of the routing rules that decided it, quoted.
3. **In hindsight**: whether that was the cheapest tier that could have done it. Say so plainly when it was not.

Then ask once: "Right, or should that kind of request go elsewhere?" If the message that invoked this, or `$ARGUMENTS`, already says where it should have gone, do not ask: give the three lines and record the row as below.

- The user says it was right: stop there.
- The user names another tier or agent: append one row to the feedback file named at the end of the routing rules, in the form `| date | situation | routed to | should be | why |`. Write the situation in general terms (the kind of request, not its details), put the user's own reason in the last column, and use today's date. Then say in one line what will be routed differently from now on. A row changes only which tier does a kind of work, never the confirmation gate.
- The user describes a miss that is not in this conversation: ask for the message that was misrouted and record the row from what they tell you.

Do not run the work again unless the user asks for it.

# Ehancements to ka-overseer

Date: 2026-12-02

Context:

I now run the overseer and other work on a GCP VM rather than on my local Mac.  The sessions all run in tmux panes.  This provides a number of benefits that are probably obvious but also some more friction.  

The main thing I'd like to solve today is decision-making toil/friction.  My primary interface for deailing with "my queue" -- todo items held for me -- is to chat with the Overseer.  Usually what happens is I attach to tmux and find an extremely terse list of questions that assume I have read whatever has transpired in the intervening hours (I have not.)

So it looks like:

- Q56: The thing about the whatsit
- Q57: Your call on the credentials change
- Q62: A: Keep the switch or B: drop it?  (I recommend A)
- Re-run the profile test
- ...

So then I spend an hour going through these one by one "Ok, what's Q57?".  Overseer re-explains, often wants me to run "! some long command", etc.  The scrollback is voluminous and harder to navigate in tmux.  Whenever I start interacting with the Overseer, my prior answers result in immediate further scrollback to be generated which makes it quite frustrating.

We have a dashboard that summarizes a lot of things, it's often too terse to read enough of the action items to be useful.  I'd like to transform this into an inbox, where I see a quick summary of all the items waiting for me, expand them to read the full context, and act on them.

## Tech stack

Currently the dashboard is a static html file that is constantly updated by running 'watch.sh' in a terminal somewhere.  This'll need to change for it to be more dynamic.  We'll need to run a server instead. Feel free to mine ~/sharpei/ for a ready-made python single-page app for any components or design pieces to lift.

HTTPS will be mandatory for a cloud-hosted interface, and we'll need some kind of basic login scheme.  There will only ever be one user of an instance.

## Explicit goals / features

* The inbox shows a list of items not too dissimilar from today's top-level "band" in the dashboard
* Each item can be expanded to see details
* The most common response to these questions is to make a decision, the overseer usually asks me to pick between a set of options it labels A/B/C/D, or A.1, A.2, etc.  Let me reply to these in some way, either by selecting one of the enumerated options, or responding with a free-form text reply.
  * This reply must go back to the Overseer in a way that it can understand the context -- we need to maintain a queue / association between the questions and the inbox items and their responses.
* Sometimes the overseer wants me to run a command in its terminal, or sometimes another one.  Where viable, an inline 'execute this command' button should actually execute that in a shell and return the output.  If something goes wrong, I can send it directly to the overseer as.  If it worked, the overseer gets notification that it happened.
* When something is complete, it graduates from the inbox.
* If nothing happens in its session and its tick loop has not triggered, the overseer often will sleep for ~1 hour at a time.  We need a way to tickle it when I make decisions in the inbox.
* All of the above are me reacting to the overseer's prompting.  Would not hurt to be able to initiate from the inbox as well, so that I could just ask the overseer a question and it would respond.  This is a P1, I can always just go to tmux.




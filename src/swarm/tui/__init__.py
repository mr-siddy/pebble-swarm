"""The terminal app: what `pebble-swarm` without a command opens.

    app.py       the screen, the commands, and what happens on a key or a message
    feed.py      a swarm as lines of text (no screen, no network)
    logo.py      the dithered pebbles
    theme.py     colours, symbols and the style sheet: change the look here
    client.py    swarmd's HTTP API
    patches.py   reading a patch, and applying it to the user's folder

It holds no state of its own: everything is in swarmd, so closing it stops nothing."""

"""Phase 1 test set: 25 albums from a real library chosen to stress different cases.

Each entry is (artist, album, category). Albums are found in Music Assistant by
title search, then matched on artist name.
"""

TEST_SET: list[tuple[str, str, str]] = [
    # Rock history: rich Wikipedia articles and credits
    ("Pink Floyd", "Wish You Were Here", "prog"),
    ("Pink Floyd", "The Dark Side of the Moon", "prog"),
    ("Pink Floyd", "Animals", "prog"),
    ("King Crimson", "In the Court of the Crimson King", "prog"),
    ("Led Zeppelin", "Houses of the Holy", "rock"),
    ("The Beatles", "Abbey Road", "rock"),
    ("Radiohead", "OK Computer", "rock"),
    ("David Bowie", "The Rise and Fall of Ziggy Stardust", "rock"),
    ("Steely Dan", "Aja", "session players"),
    ("Dire Straits", "Making Movies", "rock"),
    # Jazz: dense personnel
    ("John Coltrane", "Blue Train", "jazz"),
    ("Lee Morgan", "The Sidewinder", "jazz"),
    ("The Dave Brubeck Quartet", "Time Out", "jazz"),
    ("Miles Davis", "Live Around the World", "jazz live"),
    # Live
    ("Johnny Cash", "At Folsom Prison", "live"),
    # Compilations and soundtracks
    ("David Bowie", "ChangesOneBowie", "compilation"),
    ("Steely Dan", "A Decade of Steely Dan", "compilation"),
    ("Various Artists", "O Brother, Where Art Thou", "soundtrack"),
    ("The Beatles", "Anthology 1", "outtakes"),
    ("Brian Eno", "Desert Island Selection", "compilation"),
    # Editions and remasters
    ("Dire Straits", "Dire Straits", "remaster"),
    ("The Beatles", "Let It Be... Naked", "alternate edition"),
    # Less documented
    ("Altan", "The First Ten Years", "obscure"),
    ("Alvin Youngblood Hart", "Territory", "obscure"),
    ("10,000 Maniacs", "In My Tribe", "less documented"),
]

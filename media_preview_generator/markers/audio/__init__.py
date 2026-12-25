"""Season audio matching for TV intros.

"The labelled intro set", in the comments here and in ``markers.decide``: two sets of TV episodes whose intros were
labelled from their frames (337 episodes).
"""

# Seconds per chromaprint point: a 1365-sample hop at 11025 Hz (measured 0.1238 s).
POINT_S = 4096 / 11025 / 3

# Pulse confirmation

Pulse confirmation is an optional second step for a session. After a student
checks in from the QR link, their phone watches the instructor's screen for a
few seconds and reports the rhythm it saw. The rhythm proves the phone was in
front of that screen at that moment, so a screenshot of the QR code is not
enough on its own.

It is off by default. A session turns it on at creation ("Ask students to
confirm with their camera"). Sessions without it keep the plain one-tap
check-in.

## What the student sees

1. The check-in link opens the class check-in page, as before.
2. After the check-in is saved, the page asks for the camera and watches the
   instructor's screen for about seven seconds.
3. One of three outcomes:
   - **Confirmed.** Attendance is recorded as Present or Late.
   - **We could not confirm you were in the room.** The check-in is kept and the
     instructor reviews it. Nothing is rejected and nothing is lost.
   - Camera blocked or missing: the same review path, with the same wording.

The student is never blocked by this step. A failure costs a review, not a
check-in.

## How the server decides

- The instructor's page asks the server for a rhythm. The server picks a fresh
  pattern (four onset intervals: short, short, long, short), stamps it with an
  expiry (180 seconds by default), and returns it **only** to that instructor's
  authenticated request.
- The pattern is never sent to a student and is never derived from the QR token.
  The only way to learn it is to see the screen.
- The phone reports the intervals it measured. It does not decode anything.
- The server looks for the pattern inside the report, allowing 90 ms of error on
  each interval. A match marks the record verified. Anything else marks it
  unverified and leaves it in instructor review.

The bias is deliberate: a false "unverified" costs an instructor a few seconds,
while a false "verified" would make the whole feature pointless.

## What the camera can actually do

Measured with synthetic camera feeds pushed through the real browser capture
path (getUserMedia, then canvas sampling at 30 and 15 fps):

| Scene | Result |
| --- | --- |
| Bright screen, high contrast | exact intervals, verified |
| Distant, dim screen (12 levels of change) with noise and drifting light | intervals within 1 ms, verified |
| Very dim (6 levels of change) | intervals within 1 ms, verified |
| Screen covering a quarter of the frame | intervals within 1 ms, verified |
| Screen a small part of the frame | no usable rhythm, falls to review |
| Static room, no flashing | no intervals at all, no false positive |
| A different rhythm | detected, but refused by the pattern check |

The limits worth knowing:

- The screen has to be a reasonable part of the frame. At the back of a large
  hall, or pointed at the ceiling, it falls to review.
- Bright daylight through windows and a dim projector are the two conditions
  most likely to fail. They fail into review, which is the designed outcome.
- The measurements above come from synthesised luminance, not a physical
  classroom. Real optics, rolling shutter and auto-exposure lag are approximated
  by low contrast, noise and drift, not reproduced.

## The known fallback: audio

If the camera proves unreliable in a real classroom, the same design works with
sound and is far more stable: the instructor's page plays a short tone sequence,
the student's phone records it, and the server matches the timing. A microphone
samples at 44.1 kHz with no auto-exposure, so the timing is much easier to
measure than camera luminance.

It is not implemented. It needs sound on the instructor's machine, microphone
permission on the student's, and a quiet enough room, and it would stop being a
visual feature. Camera detection is the honest version of the feature the
project describes; audio is the reliability upgrade to consider with evidence
from a real room.

## Settings

| Environment variable | Default | Meaning |
| --- | --- | --- |
| `PUPSCAN_PULSE_CHALLENGE_TTL_SECONDS` | 180 | How long an issued rhythm stays usable |
| `PUPSCAN_PULSE_FLASH_MS` | 350 | How long each flash stays on |
| `PUPSCAN_PULSE_TOLERANCE_MS` | 90 | Allowed error per interval |
| `PUPSCAN_PULSE_MIN_INTERVALS` | 3 | Fewest intervals before a report can verify |

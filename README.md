# Tuxleaf

This is a Kindle for Linux Application.

Amazon doesn't publish a native Linux application on Linux. While the Web reader is available, any documents you send to Kindle don't show up there.


Tuxleaf was my experiment in making Amazon’s Android reader feel at home on Linux. Using an android emulator which I was able to get lean, intractable with low latency and even use keyboard shortcuts. Once installed it went straight to the kindle login. No fiddling with emulation or android at all. It felt exactly like a native up.

**This is a source-only case study.** There’s no installer, release build, update feed or automated runtime download here. This snapshot can’t launch the reader on its own.

## How it worked

- [Window and input handling](packaging/flatpak/) adapted scrcpy so I could tile the reader, turn pages with the wheel and search with Ctrl+F.
- [Session management](tuxleaf) let the Android session pause between reads to avoid a full startup each time.
- [Desktop preferences](packaging/flatpak/kfl-flatpak-app.py) used available hardware to choose how long to keep the session in memory.

## Why I stopped short of a release

My prototype relied on a Google Android emulator image with ARM translation. [Google’s SDK terms](https://developer.android.com/studio/terms) restrict how covered components can be used. [Amazon’s Kindle terms](https://digprjsurvey.amazon.com/csad/help/node/201014950?theme=light) refer to supported devices. I couldn’t establish permission for this everyday reading setup. Neither the Android image nor Amazon’s app is included.

Tuxleaf is independent of Amazon and Google. Neither company endorses it. The prototype left book copy protection in place. Sign-in happened inside the Android app, but the [display helper](scrcpy-server/secure-display.patch) had elevated access inside Android. I haven’t independently audited that path. **I don’t recommend using a real account with this experiment.**

## Run the offline tests

From the repository root on Linux with Bash and Python 3, run `bash tests/run.sh`. The tests use simulated inputs. They don’t verify live sign-in, cloud access or reading performance.

Original code uses the [MIT license](LICENSE). The scrcpy patches are covered by [Apache 2.0](LICENSE-Apache-2.0). See [NOTICE](NOTICE) for attribution.

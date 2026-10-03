"""Run the actual bundled seek bridge against delayed/repeated player replies."""
from pathlib import Path
import subprocess


def test_youtube_seek_bridge_waits_for_current_playback() -> None:
    source = (Path(__file__).parents[1] / "apps/apple/SoVoice/Playback/SourcePlayerView.swift").read_text()
    bridge = source.split("let seekToken=0;", 1)[1].split("</script>", 1)[0]
    script = """
const assert = require('node:assert/strict');
let timers=[], events=[], actual=0, state=2;
const player={seekTo(){},playVideo(){},getCurrentTime:()=>actual,getPlayerState:()=>state};
const report=(kind,value)=>events.push([kind,value]);
const setTimeout=fn=>timers.push(fn);
let seekToken=0;
""" + bridge + """
seek(30); assert.equal(events.length,0);
seek(60); actual=60.5; state=1;
while(timers.length) timers.shift()();
assert.deepEqual(events,[['position',60.5]]);
events=[]; state=2; actual=0;
seek(90); let calls=0;
while(timers.length){timers.shift()();assert.ok(++calls<=32);}
assert.deepEqual(events,[['unknown',0]]);
"""
    subprocess.run(["node", "-e", script], check=True, capture_output=True, text=True, timeout=10)

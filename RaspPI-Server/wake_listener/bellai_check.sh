#!/bin/bash
SERVICE=$(systemctl cat bellai-listener 2>/dev/null | grep '^ExecStart=')
HERE=$(cd "$(dirname "$0")" && pwd)

# Reads one of the listener's settings (like --server) from the bellai-listener service.
setting() {
  echo "$SERVICE" | grep -oP -- "--$1 \K\S+"
}

SERVER=$(setting server)
TTS=$(setting tts)
SPEAKER=$(setting speaker)
API=$(setting api)
API=${API:-http://127.0.0.1:8000/api}

# Prints a passed (✓) or failed (✗) line.
result() {
  if [ "$1" = 0 ]; then echo "  ✓ $2"; else echo "  ✗ $3"; fi
}

# Restarts Bluetooth, reconnects the speaker until BlueALSA can play to it, and plays the chime.
reset_bluetooth() {
  echo "Bluetooth speaker"
  if [ -z "$SPEAKER" ]; then
    echo "  ✗ no --speaker in the bellai-listener service"
    return
  fi
  sudo systemctl restart bluetooth
  sleep 3
  sudo systemctl restart bluealsa
  sleep 1
  for _ in 1 2 3 4 5; do
    bluetoothctl connect "$SPEAKER" >/dev/null 2>&1
    sleep 2
    bluealsa-aplay -L 2>/dev/null | grep -q "$SPEAKER" && break
  done
  bluealsa-aplay -L 2>/dev/null | grep -q "$SPEAKER"
  result $? "$SPEAKER connected" "$SPEAKER not connected. Is it on, nearby, and not connected to a phone?"
  aplay -q "$HERE/listening.wav" 2>/dev/null
  result $? "chime played" "couldn't play the chime"
}

# Checks the Wi-Fi, the AI server, the voice server and api.py.
check_servers() {
  echo "Network"
  echo "  Wi-Fi: $(iw dev wlan0 link | awk -F': ' '/SSID/{print $2}'), Pi IP: $(hostname -I)"
  echo "AI server"
  curl -s -m 5 "$SERVER/api/version" | grep -q version
  result $? "AI server answering at $SERVER" "can't reach $SERVER. Is it on the same Wi-Fi, and is the IP right?"
  curl -s -m 5 "$TTS/health" | grep -q '"tts":true'
  result $? "voice server answering at $TTS" "can't reach the voice server at $TTS"
  echo "Pi API"
  reply=$(curl -s -m 60 -X POST "$API/chat" -H "Content-Type: application/json" -d '{"request":"Say hi in five words."}')
  echo "$reply" | grep -q '"response"'
  result $? "api.py answered: $reply" "api.py: ${reply:-not running on port 8000}"
}

reset_bluetooth
check_servers
sudo systemctl restart bellai-listener
echo "Listener restarted. Say \"BellAi\" to test."

#!/bin/bash

# ---- CONFIG ----
SSID="DebianHotspot"
PASSWORD="13123244"
INTERFACE=$(nmcli device status | awk '/wifi/ {print $1; exit}')

echo "Using Wi-Fi interface: $INTERFACE"

# Install required packages
sudo apt update
sudo apt install -y network-manager openssh-server

# Enable SSH
sudo systemctl enable ssh
sudo systemctl start ssh

# Start hotspot
sudo nmcli device wifi hotspot ifname "$INTERFACE" ssid "$SSID" password "$PASSWORD"

# Get hotspot IP
IP=$(ip -4 addr show "$INTERFACE" | grep -oP '(?<=inet\s)\d+(\.\d+){3}')

echo ""
echo "======================================"
echo " Hotspot Created!"
echo " SSID: $SSID""narration": "The stranger reads the name on the tag, pulls out a phone… and the dog’s tail begins to wag."
echo " Password: $PASSWORD"
echo ""
echo " Debian IP Address: $IP"
echo ""
echo " On Windows, run:"
echo ""
echo " scp username@$IP:/home/username/file.txt C:\Users\YourName\Downloads\ "
echo ""
echo " Replace 'username' with your Debian username."
echo "======================================"
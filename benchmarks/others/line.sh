#!/bin/bash
# line.sh COMMAND...: run a command as this user behind a line of 40 Mbit/s with 100 ms of buffer.
set -euo pipefail
out=$(ip -o route get 1.1.1.1 | sed -E 's/.* dev ([^ ]+).*/\1/')
sudo ip netns add home
sudo ip link add line0 type veth peer name eth0 netns home
sudo ip addr add 10.77.0.1/24 dev line0
sudo ip link set line0 up
sudo ip -n home addr add 10.77.0.2/24 dev eth0
sudo ip -n home link set eth0 up
sudo ip -n home link set lo up
sudo ip -n home route add default via 10.77.0.1
sudo sysctl -qw net.ipv4.ip_forward=1
sudo iptables -t nat -A POSTROUTING -s 10.77.0.0/24 -o "$out" -j MASQUERADE
sudo iptables -I FORWARD -i line0 -j ACCEPT
sudo iptables -I FORWARD -o line0 -j ACCEPT
sudo tc qdisc add dev line0 root tbf rate 40mbit burst 16kb latency 100ms
sudo ip netns exec home tc qdisc add dev eth0 root tbf rate 40mbit burst 16kb latency 100ms
sudo mkdir -p /etc/netns/home
printf 'nameserver 1.1.1.1\nnameserver 9.9.9.9\n' | sudo tee /etc/netns/home/resolv.conf > /dev/null
exec sudo ip netns exec home sudo -u "$USER" env "PATH=$PATH" "$@"

#!/usr/bin/env python3
"""Find a SCPI instrument (port 5025) on the link attached to a given interface.

UDP packets to every address in the interface's on-link subnet make the kernel
ARP for each one; anything that answers shows up in /proc/net/arp. Those hosts
are then probed on 5025 with *IDN?.  Needs no root once the interface has an
address.
"""
import ipaddress, socket, subprocess, sys, time

IFACE = sys.argv[1] if len(sys.argv) > 1 else "eth0"
PORT = 5025

def iface_cidr(iface):
    out = subprocess.run(["ip", "-4", "-o", "addr", "show", iface],
                         capture_output=True, text=True).stdout
    for line in out.splitlines():
        for tok in line.split():
            if "/" in tok and tok[0].isdigit():
                return tok
    return None

cidr = iface_cidr(IFACE)
if not cidr:
    print(f"{IFACE} has no IPv4 address — add one first")
    sys.exit(2)
net = ipaddress.ip_interface(cidr).network
print(f"{IFACE} = {cidr}  on-link subnet {net}  ({net.num_addresses - 2} hosts)")

ours = ipaddress.ip_interface(cidr).ip
hosts = [str(h) for h in net.hosts() if h != ours]

s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
sent = 0
for _ in range(2):                      # two passes: first can overrun the ARP queue
    for h in hosts:
        try:
            s.sendto(b"*IDN?\n", (h, PORT))
            sent += 1
        except OSError:
            pass
s.close()
print(f"triggered ARP on {sent} address:port pairs, waiting for neighbours…")
time.sleep(4)

neigh = []
with open("/proc/net/arp") as fh:
    next(fh)
    for line in fh:
        f = line.split()
        if len(f) >= 6 and f[5] == IFACE and f[2] != "0x0":
            neigh.append(f[0])
print(f"neighbours answering ARP on {IFACE}: {neigh or 'none'}")

found = []
for ip in neigh:
    c = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    c.settimeout(1.5)
    try:
        if c.connect_ex((ip, PORT)) != 0:
            continue
        c.sendall(b"*IDN?\n")
        idn = c.recv(1024).decode("ascii", "replace").strip()
        found.append((ip, idn))
        print(f"  INSTRUMENT {ip}:{PORT} -> {idn}")
    except OSError:
        pass
    finally:
        c.close()

if not found:
    print("no SCPI instrument answered on 5025")
sys.exit(0 if found else 1)

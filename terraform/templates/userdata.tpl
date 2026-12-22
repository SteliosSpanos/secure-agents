#!/bin/bash
exec > /var/log/nat-setup.log 2>&1
set -euo pipefail
set -x

echo "=== NAT Setup Started at $(date) ==="
echo "Private subnet CIDR: ${private_subnet_cidr}"
echo "Private subnet 2 CIDR: ${private_subnet_2_cidr}"

# Enable IP forwarding immediately
echo 1 > /proc/sys/net/ipv4/ip_forward
echo 0 > /proc/sys/net/ipv4/conf/all/send_redirects

# Make IP forwarding persistent
cat <<EOF > /etc/sysctl.d/99-nat.conf
net.ipv4.ip_forward = 1
net.ipv4.conf.all.send_redirects = 0
EOF

sysctl -p /etc/sysctl.d/99-nat.conf

# Find the primary network interface
# awk reads all input; `| head -1` could SIGPIPE the pipeline under pipefail
PRIMARY_IF=$(ip route show default | awk 'NR==1{print $5}')
echo "Primary interface: $PRIMARY_IF"

# AL2023 pins dnf to the AMI's release, which would leave weekly patching with nothing to install
echo latest > /etc/dnf/vars/releasever

# Install iptables (iptables-services also provides the iptables.service that restores rules on boot)
dnf install -y iptables-services

# Configure NAT with iptables
# MASQUERADE: Rewrite source IP of outbound packets from private subnets
iptables -t nat -A POSTROUTING -s ${private_subnet_cidr} -o $PRIMARY_IF -j MASQUERADE
iptables -t nat -A POSTROUTING -s ${private_subnet_2_cidr} -o $PRIMARY_IF -j MASQUERADE

# FORWARD: Allow traffic forwarding
iptables -P FORWARD ACCEPT
iptables -A FORWARD -m state --state RELATED,ESTABLISHED -j ACCEPT
iptables -A FORWARD -s ${private_subnet_cidr} -j ACCEPT
iptables -A FORWARD -s ${private_subnet_2_cidr} -j ACCEPT

# Save rules and restore them on boot
iptables-save > /etc/sysconfig/iptables
systemctl enable iptables.service

# Verify configuration
echo "=== Verification ==="
echo "IP forwarding: $(cat /proc/sys/net/ipv4/ip_forward)"
echo ""
echo "NAT rules:"
iptables -t nat -L -n -v
echo ""
echo "FORWARD rules:"
iptables -L FORWARD -n -v

# Everything below runs after NAT so a failure here can't abort NAT setup

# Weekly patching needs more than the 1 GB of a t3.micro; without swap it hangs the instance
dd if=/dev/zero of=/swapfile bs=1M count=2048
chmod 600 /swapfile
mkswap /swapfile
swapon /swapfile
echo "/swapfile none swap defaults 0 0" >> /etc/fstab

# AL2023 ships without rsyslog, which writes /var/log/messages
dnf install -y rsyslog
systemctl enable --now rsyslog

# Install and configure CloudWatch Agent
dnf install -y amazon-cloudwatch-agent

cat > /opt/aws/amazon-cloudwatch-agent/etc/amazon-cloudwatch-agent.json << CWEOF
{
  "logs": {
    "logs_collected": {
      "files": {
        "collect_list": [
          {
            "file_path": "/var/log/nat-setup.log",
            "log_group_name": "${log_group_name}",
            "log_stream_name": "{instance_id}/nat-setup"
          },
          {
            "file_path": "/var/log/messages",
            "log_group_name": "${log_group_name}",
            "log_stream_name": "{instance_id}/messages"
          }
        ]
      }
    }
  }
}
CWEOF

/opt/aws/amazon-cloudwatch-agent/bin/amazon-cloudwatch-agent-ctl \
  -a fetch-config \
  -m ec2 \
  -s \
  -c file:/opt/aws/amazon-cloudwatch-agent/etc/amazon-cloudwatch-agent.json

echo "=== NAT Setup Completed at $(date) ==="

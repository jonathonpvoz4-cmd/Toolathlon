"""Build Poste's local benchmark relay ACL from its actual container network."""
import argparse
import ipaddress
import json
import os
import re
import subprocess


# Preserve the benchmark's existing private-network policy.
DEFAULT_SOURCES = ('127.0.0.0/8', '192.168.0.0/16', '172.16.0.0/12', '10.0.0.0/8')


def gateway_sources(inspected):
    sources = []
    # Host-network tasks access the published SMTP port through this gateway.
    # Trust that precise address, not every container or a guessed 172.x subnet.
    networks = inspected.get('NetworkSettings', {}).get('Networks', {})
    for network in networks.values():
        for field in ('Gateway', 'IPv6Gateway'):
            value = network.get(field)
            if value:
                address = ipaddress.ip_address(value)
                sources.append(f'{address}/{address.max_prefixlen}')
    return list(dict.fromkeys(sources))


def relay_sources(inspected, extra=''):
    sources = list(DEFAULT_SOURCES) + gateway_sources(inspected)
    for value in filter(None, re.split(r'[,\s]+', extra.strip())):
        network = ipaddress.ip_network(value, strict=False)
        if network.prefixlen == 0:
            raise ValueError('SMTP trusted sources must not allow every address')
        sources.append(str(network))
    return list(dict.fromkeys(sources))


# Poste's relay ACL does not exempt clients from block_bad_connections.
# Use its native guard whitelist for the precise local bridge gateways only.
TRUST_GATEWAY_PHP = r'''
$db = new PDO('sqlite:/data/users.db');
$db->setAttribute(PDO::ATTR_ERRMODE, PDO::ERRMODE_EXCEPTION);
$db->exec('PRAGMA busy_timeout=5000');
$db->beginTransaction();
try {
    foreach (json_decode($argv[1], true, 512, JSON_THROW_ON_ERROR) as $source) {
        $ip = explode('/', $source)[0];
        $packed = inet_pton($ip);
        if ($packed === false) throw new RuntimeException('Invalid gateway address');
        $query = $db->prepare('SELECT block FROM guard WHERE identifier = ?');
        $query->execute([$source]);
        $row = $query->fetch(PDO::FETCH_ASSOC);
        if ($row && $row['block']) throw new RuntimeException('Gateway is explicitly blocked: '.$source);
        if (!$row) {
            $insert = $db->prepare('INSERT INTO guard (identifier, block, priority, start, "end", comment) VALUES (?, 0, 1000, ?, ?, ?)');
            $insert->bindValue(1, $source);
            $insert->bindValue(2, $packed, PDO::PARAM_LOB);
            $insert->bindValue(3, $packed, PDO::PARAM_LOB);
            $insert->bindValue(4, 'Toolathlon local bridge gateway');
            $insert->execute();
        }
    }
    $db->commit();
} catch (Throwable $error) {
    $db->rollBack();
    throw $error;
}
'''


def trust_gateways(runtime, container, inspected):
    sources = gateway_sources(inspected)
    if not sources:
        return
    subprocess.run([runtime, 'exec', container, 'php', '-r', TRUST_GATEWAY_PHP,
                    json.dumps(sources)], check=True, capture_output=True, text=True, timeout=30)
    # The native whitelist takes precedence over automatic bans. Remove only
    # this gateway's previous automatic ban/counter; leave other clients alone.
    keys = []
    for source in sources:
        address = ipaddress.ip_interface(source).ip
        subnet = (str(ipaddress.ip_network(f'{address}/56', strict=False))
                  if address.version == 6 else source)
        keys.extend((f'guard|{subnet}', f'bbc|{subnet}'))
    subprocess.run([runtime, 'exec', container, 'redis-cli', '-s', '/var/run/redis/redis.sock',
                    'DEL', *keys], check=True, capture_output=True, text=True, timeout=15)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--runtime', choices=['docker', 'podman'], required=True)
    parser.add_argument('--container', required=True)
    parser.add_argument('--trust-gateways', action='store_true')
    args = parser.parse_args()
    try:
        result = subprocess.run([args.runtime, 'inspect', '--', args.container],
                                check=True, capture_output=True, text=True, timeout=15)
        inspected = json.loads(result.stdout)
        if not isinstance(inspected, list) or len(inspected) != 1:
            raise ValueError('Expected one mail container')
        sources = relay_sources(inspected[0], os.getenv('POSTE_SMTP_TRUSTED_SOURCES', ''))
        if args.trust_gateways:
            trust_gateways(args.runtime, args.container, inspected[0])
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, AttributeError):
        parser.exit(1, 'Cannot build SMTP relay ACL; check the container network and POSTE_SMTP_TRUSTED_SOURCES.\n')
    print('\n'.join(sources))


if __name__ == '__main__':
    main()

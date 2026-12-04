"""Use pinned EG launcher after enforcing fixed project + environment boundaries.

No HTTP caller may choose host paths, images, service accounts or arbitrary
volume/env settings. This is a trusted internal gateway, not end-user auth.
"""
import argparse
import os
import sys

import launch_kubernetes

parser = argparse.ArgumentParser()
parser.add_argument('--project', required=True, choices=['a', 'b'])
known, rest = parser.parse_known_args()
os.environ['KERNEL_PROJECT'] = known.project

# EG's upstream launcher forwards its entire environment by default. Replace
# that step to keep authentication and gateway/Kubernetes settings out of Pods.
ALLOWED = {'PORT_RANGE', 'PUBLIC_KEY', 'RESPONSE_ADDRESS', 'KERNEL_ID'}


def extend_pod_env(pod):
    container = pod['spec']['containers'][0]
    container['env'] = [{'name': name, 'value': os.environ[name]}
                        for name in sorted(ALLOWED) if name in os.environ]
    return pod


launch_kubernetes.extend_pod_env = extend_pod_env
sys.argv = [sys.argv[0], *rest]
# Execute upstream main block with the overridden function in its namespace.
source = open(launch_kubernetes.__file__, encoding='utf-8').read()
main_block = source.split('if __name__ == "__main__":', 1)[1]
exec(compile('if True:' + main_block, launch_kubernetes.__file__, 'exec'),
     launch_kubernetes.__dict__)

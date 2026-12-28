"""Anonymous public OCI acquisition with pinned DNS, digests and expansion caps."""
from __future__ import annotations

import gzip
import hashlib
import http.client
import ipaddress
import json
from pathlib import Path
import re
import socket
import ssl
import time
import tarfile
from urllib.parse import quote, urlencode, urljoin, urlsplit

from .public_network import connect_public

# Protocol ceiling; the effective companion image limit comes from worker
# ceilings and Lynewright resource settings.
MAX_PUBLIC_IMAGE_BYTES = 8_589_934_592


def unique_object(pairs):
    value={}
    for key,item in pairs:
        if key in value:raise ValueError('OCI JSON contains duplicate keys.')
        value[key]=item
    return value


def decode_json(value):return json.loads(value,object_pairs_hook=unique_object)


class PinnedHTTPS(http.client.HTTPSConnection):
    def connect(self):
        raw=connect_public(self.host,self.port or 443,timeout=min(self.timeout,5))
        try:
            self.sock = ssl.create_default_context().wrap_socket(raw, server_hostname=self.host)
        except BaseException:
            raw.close(); raise


def fetch(url, *, headers=None, maximum=1_000_000, destination=None, check=lambda: None):
    headers = dict(headers or {})
    for _ in range(4):
        parts = urlsplit(url)
        if parts.scheme != 'https' or parts.port not in {None,443} or not parts.hostname or parts.username or parts.password or parts.fragment:
            raise ValueError('OCI acquisition requires public HTTPS without URL credentials.')
        connection = PinnedHTTPS(parts.hostname, timeout=15)
        try:
            connection.request('GET', (parts.path or '/') + ('?' + parts.query if parts.query else ''), headers=headers)
            response = connection.getresponse()
            response_headers = {k.lower():v for k,v in response.getheaders()}
            if response.status in {301,302,303,307,308}:
                next_url = urljoin(url, response_headers.get('location',''))
                if urlsplit(next_url).netloc != parts.netloc: headers.pop('Authorization', None)
                url = next_url; continue
            if response.status not in {200,401}: raise ValueError('Public OCI request was refused.')
            limit = min(maximum,16384) if response.status == 401 else maximum
            if response_headers.get('content-length') and int(response_headers['content-length']) > limit:
                raise ValueError('OCI response exceeds its declared budget.')
            output = destination.open('xb') if destination is not None and response.status == 200 else None
            try:
                data = bytearray(); total = 0; digest = hashlib.sha256()
                while chunk := response.read(min(65536, limit-total+1)):
                    check(); total += len(chunk)
                    if total > limit: raise ValueError('OCI response exceeds its byte budget.')
                    digest.update(chunk)
                    if output: output.write(chunk)
                    else: data.extend(chunk)
                return response.status, response_headers, bytes(data), total, digest.hexdigest()
            finally:
                if output: output.close()
        finally: connection.close()
    raise ValueError('OCI response exceeded its redirect limit.')


class PublicOCI:
    def __init__(self, reference, platform, maximum, *, check=lambda: None):
        domain, suffix = reference.split('/',1); self.repository, self.digest = suffix.rsplit('@',1)
        if domain not in {'docker.io','ghcr.io','quay.io'} or not re.fullmatch(r'sha256:[a-f0-9]{64}',self.digest):
            raise ValueError('Unsupported public OCI reference.')
        self.domain = domain; self.registry = 'registry-1.docker.io' if domain == 'docker.io' else domain
        self.platform, self.maximum, self.check = platform, maximum, check
        # Larger approved images get proportionally more transfer time (about 4 MB/s floor).
        self.token = ''; self.deadline = time.monotonic()+180+max(0, int(maximum)-1_073_741_824)//4_000_000

    @classmethod
    def inspect(cls,reference,platform):
        if platform not in {'linux/amd64','linux/arm64'} or len(reference)>2048:
            raise ValueError('OCI inspection needs an explicit admitted Linux platform.')
        if '@' in reference:
            source,digest=reference.rsplit('@',1);tag=digest
        else:
            source=reference
            if ':' in reference.rsplit('/',1)[-1]:source,tag=reference.rsplit(':',1)
            else:tag='latest'
            if not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}',tag):raise ValueError('OCI tag is invalid.')
            digest='sha256:'+'0'*64
        domain,repository=source.split('/',1)
        if any(not re.fullmatch(r'[a-z0-9]+(?:[._-]+[a-z0-9]+)*',p) for p in repository.split('/')):
            raise ValueError('OCI repository path is invalid.')
        client=cls(source+'@'+digest,platform,MAX_PUBLIC_IMAGE_BYTES)
        reply=client.request('manifests/'+tag)
        observed='sha256:'+reply[4]
        if '@' in reference and observed!=digest:raise ValueError('OCI manifest differs from its pinned digest.')
        value=decode_json(reply[2]);selected_digest=observed
        if isinstance(value.get('manifests'),list):
            matches=[v for v in value['manifests'] if str(v.get('platform',{}).get('os'))+'/'+str(v.get('platform',{}).get('architecture'))==platform and v.get('platform',{}).get('variant','') in {'','v8'}]
            if len(matches)!=1:raise ValueError('OCI index has no unambiguous requested platform.')
            selected_digest=client.descriptor(matches[0],1_000_000)
            value,_=client.manifest(selected_digest)
        layers=value.get('layers')
        if not isinstance(layers,list) or not 1<=len(layers)<=64:raise ValueError('OCI image has an unsupported layer layout.')
        for layer in layers:client.descriptor(layer,MAX_PUBLIC_IMAGE_BYTES)
        config_digest=client.descriptor(value.get('config'),1_000_000)
        config_reply=client.request('blobs/'+config_digest,maximum=value['config']['size'])
        if 'sha256:'+config_reply[4]!=config_digest or config_reply[3]!=value['config']['size']:
            raise ValueError('OCI config differs from its descriptor.')
        config=decode_json(config_reply[2])
        if str(config.get('os'))+'/'+str(config.get('architecture'))!=platform:raise ValueError('OCI config platform differs from the requested target.')
        declaration=config.get('config') or {}
        def argv(key):
            value=declaration.get(key) or []
            if not isinstance(value,list):return []
            return [str(item)[:2048] for item in value[:32]]
        allowed_media={'application/vnd.oci.image.layer.v1.tar+gzip','application/vnd.docker.image.rootfs.diff.tar.gzip','application/vnd.oci.image.layer.v1.tar'}
        blockers=[]
        if any(layer.get('mediaType') not in allowed_media for layer in layers):blockers.append('unsupported_layer_compression')
        if sum(v['size'] for v in layers)>MAX_PUBLIC_IMAGE_BYTES:blockers.append('compressed_image_budget_exceeded')
        return {'reference':source+'@'+observed,'manifest_digest':selected_digest,'target_platform':platform,
                'layer_count':len(layers),'compressed_bytes':sum(v['size'] for v in layers),
                'image_user':str(declaration.get('User') or '')[:128],'entrypoint':argv('Entrypoint'),'command':argv('Cmd'),
                'working_dir':str(declaration.get('WorkingDir') or '')[:512],
                'acquisition_supported':not blockers,'blockers':blockers,
                'status':'manifest_inspected','installed':False,'expanded_size_verified':False,
                'next_action':'Inspect the upstream source/license. Use the immutable reference in an approved companion declaration; complete layer/config/expansion checks occur before loading.'}

    def bound(self):
        self.check()
        if time.monotonic() > self.deadline: raise ValueError('OCI acquisition exceeded its time budget.')

    def request(self, path, *, maximum=1_000_000, destination=None):
        url = 'https://' + self.registry + '/v2/' + self.repository + '/' + path
        accept = ','.join(['application/vnd.oci.image.index.v1+json','application/vnd.docker.distribution.manifest.list.v2+json',
                          'application/vnd.oci.image.manifest.v1+json','application/vnd.docker.distribution.manifest.v2+json'])
        headers = {'Accept':accept}
        if self.token: headers['Authorization'] = 'Bearer '+self.token
        result = fetch(url, headers=headers, maximum=maximum, destination=destination, check=self.bound)
        if result[0] == 401:
            challenge = result[1].get('www-authenticate','')
            if not challenge.startswith('Bearer '): raise ValueError('OCI registry requires unsupported authentication.')
            values = dict(re.findall(r'([a-z]+)="([^"]*)"',challenge[7:]))
            realm = values.get('realm','')
            admitted = {'docker.io':'https://auth.docker.io/token','ghcr.io':'https://ghcr.io/token','quay.io':'https://quay.io/v2/auth'}
            if realm != admitted[self.domain] or not re.fullmatch(r'[A-Za-z0-9_.-]{1,128}',values.get('service','')):
                raise ValueError('OCI authentication realm/service is not admitted.')
            token_result = fetch(realm+'?'+urlencode({'service':values['service'],'scope':'repository:'+self.repository+':pull'}),maximum=16384,check=self.bound)
            value = decode_json(token_result[2]); self.token = value.get('token') or value.get('access_token') or ''
            if not isinstance(self.token,str) or not re.fullmatch(r'[A-Za-z0-9_.~+/=-]{1,16384}',self.token): raise ValueError('Invalid anonymous OCI token.')
            headers['Authorization'] = 'Bearer '+self.token
            result = fetch(url,headers=headers,maximum=maximum,destination=destination,check=self.bound)
        if result[0] != 200: raise ValueError('Public OCI acquisition was not authorized.')
        return result

    @staticmethod
    def descriptor(value, maximum):
        if not isinstance(value,dict) or not re.fullmatch(r'sha256:[a-f0-9]{64}',str(value.get('digest',''))) or type(value.get('size')) is not int or not 1 <= value['size'] <= maximum:
            raise ValueError('OCI descriptor is invalid or exceeds its budget.')
        return value['digest']

    def manifest(self, digest):
        result = self.request('manifests/'+digest)
        if 'sha256:'+result[4] != digest: raise ValueError('OCI manifest does not match the pinned digest.')
        return decode_json(result[2]), result[2]

    def acquire(self, directory: Path):
        directory.mkdir(mode=0o700, exist_ok=False)
        manifest, raw = self.manifest(self.digest)
        if isinstance(manifest.get('manifests'),list):
            os_name, architecture = self.platform.split('/')
            matches = [v for v in manifest['manifests'] if v.get('platform',{}).get('os') == os_name and v.get('platform',{}).get('architecture') == architecture and v.get('platform',{}).get('variant','') in {'','v8'}]
            if len(matches) != 1: raise ValueError('OCI index has no unambiguous target platform.')
            manifest, raw = self.manifest(self.descriptor(matches[0],1_000_000))
        if manifest.get('schemaVersion') != 2 or not isinstance(manifest.get('layers'),list) or not 1 <= len(manifest['layers']) <= 64:
            raise ValueError('Unsupported OCI image manifest.')
        config_digest = self.descriptor(manifest.get('config'),1_000_000)
        config = self.request('blobs/'+config_digest,maximum=manifest['config']['size'])
        if config_digest != 'sha256:'+config[4] or config[3] != manifest['config']['size']: raise ValueError('OCI config identity changed.')
        metadata = decode_json(config[2])
        if metadata.get('os')+'/'+metadata.get('architecture') != self.platform: raise ValueError('OCI config platform differs from approval.')
        if len(metadata.get('rootfs',{}).get('diff_ids',[])) != len(manifest['layers']): raise ValueError('OCI rootfs layer identity is incomplete.')
        (directory/config_digest[7:]).write_bytes(config[2])
        compressed = expanded = 0
        seen = set()
        for index, layer in enumerate(manifest['layers']):
            digest = self.descriptor(layer,self.maximum)
            compressed += layer['size']
            if compressed > self.maximum: raise ValueError('OCI compressed layer set exceeds its budget.')
            media = layer.get('mediaType','')
            if media not in {'application/vnd.oci.image.layer.v1.tar+gzip','application/vnd.docker.image.rootfs.diff.tar.gzip','application/vnd.oci.image.layer.v1.tar'}:
                raise ValueError('Unsupported OCI compression; gzip or plain tar is required.')
            path = directory/digest[7:]
            if digest not in seen:
                result = self.request('blobs/'+digest,maximum=layer['size'],destination=path)
                if result[3] != layer['size'] or 'sha256:'+result[4] != digest: raise ValueError('OCI layer identity changed.')
                seen.add(digest)
            diff = hashlib.sha256()
            stream = path.open('rb') if media.endswith('.tar') else gzip.open(path,'rb')
            with stream:
                while chunk := stream.read(65536):
                    self.bound(); expanded += len(chunk); diff.update(chunk)
                    if expanded > self.maximum: raise ValueError('OCI expanded layer set exceeds its budget.')
            expected = metadata['rootfs']['diff_ids'][index]
            if expected != 'sha256:'+diff.hexdigest(): raise ValueError('OCI expanded layer identity changed.')
            from execution_contracts.source_inputs import bounded_tar_headers
            with (path.open('rb') if media.endswith('.tar') else gzip.open(path,'rb')) as stream:
                bounded_tar_headers(stream,max_bytes=self.maximum,check=self.bound)
            files = file_bytes = 0
            with tarfile.open(path,'r|' if media.endswith('.tar') else 'r|gz') as archive:
                for member in archive:
                    self.bound(); files += 1; file_bytes += member.size
                    if member.sparse or any(k.startswith('GNU.sparse') for k in member.pax_headers) or files > 100000 or file_bytes > self.maximum:
                        raise ValueError('OCI sparse files or expanded file budget are unsupported.')
                    name=member.name
                    while name.startswith('./'):name=name[2:]
                    if name.startswith('/') or '\\' in name or any(p=='..' for p in name.split('/')):
                        raise ValueError('OCI layer contains an escaping path.')
        (directory/'manifest.json').write_bytes(raw)
        return {'image_id':config_digest,'manifest_sha256':hashlib.sha256(raw).hexdigest(),'compressed_bytes':compressed,'expanded_bytes':expanded}

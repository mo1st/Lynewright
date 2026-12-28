import gzip,hashlib,io,json,tarfile
import pytest
from execution_contracts.oci_acquisition import PublicOCI


def image(payload=b'fixture', *, escaping=False):
    stream=io.BytesIO()
    with tarfile.open(fileobj=stream,mode='w') as archive:
        member=tarfile.TarInfo('../escape' if escaping else 'app/data');member.size=len(payload)
        archive.addfile(member,io.BytesIO(payload))
    raw=stream.getvalue();layer=gzip.compress(raw)
    config=json.dumps({'os':'linux','architecture':'amd64','rootfs':{'type':'layers','diff_ids':['sha256:'+hashlib.sha256(raw).hexdigest()]},
        'config':{'User':'10001','Entrypoint':['python3'],'Cmd':['app.py']}}).encode()
    digest=lambda b:'sha256:'+hashlib.sha256(b).hexdigest()
    manifest=json.dumps({'schemaVersion':2,'mediaType':'application/vnd.oci.image.manifest.v1+json','config':{
        'mediaType':'application/vnd.oci.image.config.v1+json','digest':digest(config),'size':len(config)},'layers':[{
        'mediaType':'application/vnd.oci.image.layer.v1.tar+gzip','digest':digest(layer),'size':len(layer)}]}).encode()
    return digest(manifest),{digest(manifest):manifest,digest(config):config,digest(layer):layer}


def fixture_client(monkeypatch,manifest_digest,blobs):
    def request(self,path,*,maximum=1_000_000,destination=None):
        key=path.split('/',1)[1]
        value=blobs.get(key,blobs[manifest_digest])
        assert len(value)<=maximum
        if destination:destination.write_bytes(value)
        return 200,{},value,len(value),hashlib.sha256(value).hexdigest()
    monkeypatch.setattr(PublicOCI,'request',request)
    return PublicOCI('docker.io/acme/fixture@'+manifest_digest,'linux/amd64',1_000_000)


def test_oci_hash_and_expansion_verification_precedes_import(tmp_path,monkeypatch):
    digest,blobs=image();client=fixture_client(monkeypatch,digest,blobs)
    report=client.acquire(tmp_path/'oci')
    assert report['expanded_bytes']==10240 and report['compressed_bytes']>0
    inspected=PublicOCI.inspect('docker.io/acme/fixture:latest','linux/amd64')
    assert inspected['reference']=='docker.io/acme/fixture@'+digest
    assert inspected['entrypoint']==['python3'] and inspected['image_user']=='10001'
    assert inspected['expanded_size_verified'] is False


def test_oci_rejects_compressed_expansion_and_escaping_paths(tmp_path,monkeypatch):
    digest,blobs=image(b'0'*1_100_000);client=fixture_client(monkeypatch,digest,blobs)
    with pytest.raises(ValueError,match='expanded'):client.acquire(tmp_path/'bomb')
    digest,blobs=image(escaping=True);client=fixture_client(monkeypatch,digest,blobs)
    with pytest.raises(ValueError,match='escaping'):client.acquire(tmp_path/'escaping')


def test_oci_rejects_changed_layer_bytes(tmp_path,monkeypatch):
    digest,blobs=image();client=fixture_client(monkeypatch,digest,blobs)
    manifest=json.loads(blobs[digest]);key=manifest['layers'][0]['digest'];blobs[key]=bytes(len(blobs[key]))
    with pytest.raises(ValueError,match='identity'):client.acquire(tmp_path/'changed')


@pytest.mark.parametrize('reference',['localhost/acme/image:latest','docker.io/../image:latest','https://docker.io/acme/image',
    'docker.io/acme/image@sha256:invalid','docker.io/acme/image:bad tag'])
def test_oci_inspection_rejects_unadmitted_references_without_network(reference,monkeypatch):
    def forbidden(*a,**k):raise AssertionError('Invalid reference reached network code')
    monkeypatch.setattr(PublicOCI,'request',forbidden)
    with pytest.raises(ValueError):PublicOCI.inspect(reference,'linux/amd64')

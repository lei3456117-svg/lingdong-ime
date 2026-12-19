"""Local speaker filtering; no microphone, network, native UI or transcript IO.

Thresholds are provisional engineering settings, NOT calibrated accuracy claims.
Feature-only enrollment requires explicit consent plus a held-out utterance.
"""
from dataclasses import dataclass
from pathlib import Path
import hashlib
import json
import math
import os
import stat
import tempfile
import time
import threading
import numpy as np

MODEL_SHA256='aa3cfc16963a10586a9393f5035d6d6b57e98d358b347f80c2a30bf4f00ceba2'
DIM=192
ACCEPT=.55
REJECT=.25
SAMPLE_RATE=16000


def level_normalize(audio,target_rms=.08,max_boost=32.0):
    """把小声话拉到模型习惯的电平：只改增益，不改波形形状。

    识别那一路早就这么做了（定稿路径的 target_rms 归一），声纹以前吃的是原始
    小声音频，所以同一句「识别能认、声纹不认」。这里补上同一条处理。
    """
    a=np.asarray(audio,dtype=np.float32)-float(np.mean(audio))
    if a.size==0:return a
    rms=float(np.sqrt(np.mean(a**2)))
    if not math.isfinite(rms) or rms<1e-8:return a
    peak=float(np.max(np.abs(a)))
    if rms>=target_rms or peak<=0:return a.astype(np.float32)
    p995=float(np.percentile(np.abs(a),99.5)) if a.size>100 else peak
    effective=max(0.001,max(peak*0.45,p995))
    boost=min(max_boost,target_rms/rms,0.92/effective)
    if boost<=1.0:return a.astype(np.float32)
    return np.clip(a*boost,-0.95,0.95).astype(np.float32)


def spectral_denoise(audio,n_fft=512,hop=128,oversub=1.3,floor=.15):
    """谱减降噪：用最安静的 20% 帧估噪声谱，再按 oversub 压掉。纯 numpy，无新依赖。

    小声+远场的真正杀手是信噪比而不是电平，增益救不回来；这里先估底噪再压，
    让人声在 fbank 里重新占主导。幅度谱减、相位保留、汉宁窗重叠相加还原；
    两端用镜像补垫再裁掉，避免边缘除零把能量放大。
    """
    a=np.asarray(audio,dtype=np.float32)
    if a.size<n_fft*3:return a
    orig=a.size
    padded=np.pad(a,(n_fft,n_fft),mode='reflect')
    win=np.hanning(n_fft).astype(np.float32)
    frames=np.lib.stride_tricks.sliding_window_view(padded,n_fft)[::hop]
    spec=np.fft.rfft(frames*win,axis=1)
    mag=np.abs(spec)
    phase=np.angle(spec)
    energy=mag.mean(axis=1)
    order=np.argsort(energy)
    quiet=max(1,int(len(frames)*.2))
    noise=mag[order[:quiet]].mean(axis=0)
    gain=np.clip(1.0-oversub*noise/(mag+1e-8),floor,1.0)
    rec=np.fft.irfft(mag*gain*np.exp(1j*phase),n=n_fft,axis=1).astype(np.float32)*win
    out=np.zeros(padded.size+n_fft,dtype=np.float32)
    wsum=np.zeros(padded.size+n_fft,dtype=np.float32)
    win_sq=win**2
    for i,frame in enumerate(rec):
        s=i*hop
        out[s:s+n_fft]+=frame
        wsum[s:s+n_fft]+=win_sq
    out/=np.maximum(wsum,1e-3)
    return np.ascontiguousarray(out[n_fft:n_fft+orig],dtype=np.float32)


def verify_variants(audio):
    """声纹核验用的三套音质版本：原始 / 归一化 / 归一化+降噪。

    三套都算、取最高分：原始那套保证老档案（按原始电平登记）不会因为新处理变差，
    另外两套专治小声和远场。降噪会改变波形，所以始终叠在归一化之后。
    """
    raw=np.asarray(audio,dtype=np.float32)
    norm=level_normalize(raw)
    den=spectral_denoise(norm)
    variants=[('raw',raw),('norm',norm)]
    if den.size==raw.size and np.isfinite(den).all():
        variants.append(('dn',den))
    return variants



def unit(vector):
    v=np.asarray(vector,dtype=np.float64)
    if v.shape!=(DIM,) or not np.isfinite(v).all():raise ValueError('invalid_embedding')
    norm=float(np.linalg.norm(v))
    if not math.isfinite(norm) or norm<1e-8:raise ValueError('invalid_embedding')
    return tuple(float(x) for x in v/norm)


def quality(audio,min_seconds=.8,max_seconds=120.):
    try:
        a=np.asarray(audio,dtype=np.float32)
        if a.ndim!=1 or not min_seconds*SAMPLE_RATE<=len(a)<=max_seconds*SAMPLE_RATE:return False
        if not np.isfinite(a).all():return False
        a=np.clip(a,-1.0,1.0)
        centered=a.astype(np.float64)-float(np.mean(a))
        if float(np.sqrt(np.mean(centered**2)))<1e-5:return False
        # Signal quality only, not a speech/single-speaker classifier.
        blocks=centered[:len(centered)//320*320].reshape(-1,320)
        levels=np.sqrt(np.mean(blocks**2,axis=1))
        return int(np.sum(levels>max(1e-5,float(np.max(levels))*.02)))*320>=int(.3*SAMPLE_RATE)
    except (ValueError,TypeError,OverflowError):return False


def score_voiceprint(vectors,anchors,centroid,main_weight=.7,sub_weight=.3):
    """抗噪打分：整句与各子窗口分别对每个登记锚点取最高分，再与旧算法取更高者。

    噪声里三次登记的录音条件差得最多，某一段到底像不像这个人，锚点最高分比
    「和平均向量比」更贴；同时保留旧分数只取高，所以只会比上一版更宽、不会更严。
    返回 (main_centroid, centroid_effective, best_main, best_sub, effective)。
    """
    if not vectors:raise ValueError('empty_embedding')
    centroid_scores=[float(np.dot(v,centroid)) for v in vectors]
    main_centroid=centroid_scores[0]
    if len(centroid_scores)>1:
        centroid_effective=main_weight*main_centroid+sub_weight*float(np.median(centroid_scores[1:]))
    else:
        centroid_effective=main_centroid
    best_main=max(float(np.dot(vectors[0],a)) for a in anchors)
    if len(vectors)>1:
        best_sub=max(float(np.dot(v,a)) for v in vectors[1:] for a in anchors)
        anchor_effective=main_weight*best_main+sub_weight*best_sub
    else:
        best_sub=best_main
        anchor_effective=best_main
    return (main_centroid,centroid_effective,best_main,best_sub,
            max(centroid_effective,anchor_effective))


@dataclass(frozen=True)
class Profile:
    model_sha:str
    anchors:tuple
    def __post_init__(self):
        if (type(self.model_sha) is not str or len(self.model_sha)!=64
                or any(c not in '0123456789abcdef' for c in self.model_sha)):
            raise ValueError('invalid_model_identity')
        if not 1<=len(self.anchors)<=6:raise ValueError('invalid_profile')
        object.__setattr__(self,'anchors',tuple(unit(v) for v in self.anchors))
    @property
    def centroid(self):return unit(np.mean(np.asarray(self.anchors),axis=0))


class ProfileStore:
    """One private local feature template; never pickle or raw waveform files."""
    def __init__(self,directory):
        self.directory=Path(directory)
        self.path=self.directory/'profile.json'
    def _directory_ok(self,create=False):
        if self.directory.is_symlink():raise ValueError('unsafe_profile_path')
        if create and not self.directory.exists():self.directory.mkdir(mode=0o700)
        if not self.directory.exists():return False
        s=self.directory.stat()
        if not stat.S_ISDIR(s.st_mode) or s.st_uid!=os.getuid() or stat.S_IMODE(s.st_mode)&0o077:
            raise ValueError('unsafe_profile_path')
        return True
    def load(self):
        if not self._directory_ok() or not self.path.exists():return None
        fd=os.open(self.path,os.O_RDONLY|os.O_NOFOLLOW)
        try:
            s=os.fstat(fd)
            if (not stat.S_ISREG(s.st_mode) or s.st_uid!=os.getuid()
                    or stat.S_IMODE(s.st_mode)&0o077 or s.st_size>64000):
                raise ValueError('invalid_profile')
            with os.fdopen(fd,'r',encoding='utf-8',closefd=False) as f:data=json.load(f)
            if (type(data) is not dict or set(data)!={'schema','model_sha','anchors'}
                    or type(data['schema']) is not int or data['schema']!=1
                    or type(data['anchors']) is not list or len(data['anchors'])!=3):
                raise ValueError('invalid_profile')
            return Profile(data['model_sha'],tuple(data['anchors']))
        finally:os.close(fd)
    def save(self,profile):
        name=self.stage(profile)
        try:self.commit_staged(name)
        finally:self.discard_staged(name)
    def stage(self,profile):
        """Write+fsync a private candidate file. Nothing becomes visible here."""
        self._directory_ok(create=True)
        if self.path.is_symlink():raise ValueError('unsafe_profile_path')
        payload={'schema':1,'model_sha':profile.model_sha,'anchors':profile.anchors}
        fd,name=tempfile.mkstemp(prefix='.profile-',suffix='.json',dir=self.directory)
        try:
            os.fchmod(fd,0o600)
            with os.fdopen(fd,'w',encoding='utf-8') as f:
                json.dump(payload,f,allow_nan=False);f.flush();os.fsync(f.fileno())
        except Exception:
            try:os.unlink(name)
            except OSError:pass
            raise
        return name
    def commit_staged(self,name):
        """The only step that replaces the profile file."""
        if self.path.is_symlink():raise ValueError('unsafe_profile_path')
        os.replace(name,self.path)
        # Make the rename itself durable; a file fsync alone does not persist it.
        try:
            dfd=os.open(self.directory,os.O_RDONLY)
            try:os.fsync(dfd)
            finally:os.close(dfd)
        except OSError:pass
    def discard_staged(self,name):
        try:
            if name and os.path.exists(name):os.unlink(name)
        except OSError:pass
    def sweep_staged(self,min_age=3600):
        """Best-effort removal of OUR OWN stale staged files (crash leftovers only)."""
        try:
            if not self._directory_ok():return
            now=time.time()
            for p in self.directory.glob('.profile-*.json'):
                if p.is_symlink():continue
                try:
                    if now-p.stat().st_mtime<min_age:continue
                    p.unlink()
                except OSError:pass
        except Exception:pass
    def delete(self):
        if not self._directory_ok():return
        if self.path.is_symlink():raise ValueError('unsafe_profile_path')
        if self.path.exists():self.path.unlink()
        # Deleting the archive must not leave staged anchor files behind.
        self.sweep_staged(min_age=0)


class Backend:
    """Pinned official CAM++ model, existing sherpa runtime, CPU only."""
    def __init__(self,model,expected_sha=MODEL_SHA256,sherpa_module=None):
        self.path=Path(model)
        self.model_sha=expected_sha
        self.module=sherpa_module
        self.extractor=None
        self.lock=threading.RLock()
    def ensure(self):
        with self.lock:
            if self.extractor is not None:return
            if self.path.is_symlink() or not self.path.is_file():raise ValueError('model_missing')
            with self.path.open('rb') as f:digest=hashlib.file_digest(f,'sha256').hexdigest()
            if digest!=self.model_sha:raise ValueError('model_mismatch')
            module=self.module
            if module is None:
                import sherpa_onnx as module
            config=module.SpeakerEmbeddingExtractorConfig(model=str(self.path),num_threads=2,debug=False,provider='cpu')
            if not config.validate():raise ValueError('model_config_invalid')
            extractor=module.SpeakerEmbeddingExtractor(config)
            if extractor.dim!=DIM:raise ValueError('model_dimension_invalid')
            self.extractor=extractor
    def embeddings(self,audio,split_windows=True):
        if not quality(audio):raise ValueError('quality_insufficient')
        samples=np.array(audio,dtype=np.float32,copy=True,order='C')
        with self.lock:
            self.ensure()
            # Check whole utterance AND valid local windows, not just an average identity.
            pieces=[samples]
            if split_windows:
                count=max(1,len(samples)//(2*SAMPLE_RATE))
                if count>1:
                    for part in np.array_split(samples,count):
                        if quality(part):
                            pieces.append(part)
            vectors=[]
            for part in pieces:
                stream=self.extractor.create_stream()
                stream.accept_waveform(sample_rate=SAMPLE_RATE,waveform=np.ascontiguousarray(part))
                stream.input_finished()
                if not self.extractor.is_ready(stream):continue
                vectors.append(unit(self.extractor.compute(stream)))
            if not vectors:raise ValueError('quality_insufficient')
            return vectors


class Controller:
    def __init__(self,directory,backend):
        self.directory=Path(directory)
        self.backend=backend
        self.store=ProfileStore(directory)
        self.profile=None
        self.load_status='missing'
        try:
            self.profile=self.store.load()
            if self.profile is not None:self.load_status='loaded'
        except Exception:self.load_status='invalid'
        # Startup is always ordinary mode, never silently arm a biometric filter.
        self.mode='off'
        self.revision=0
        self.pending=[]
        self.seen=set()
        self.lock=threading.RLock()
        self.active_session=None
        self._staged=None
        # Crash leftovers from an interrupted fourth sentence are unreadable anyway;
        # drop only our own old .profile-* files, never a fresh one in flight.
        self.store.sweep_staged()
    @property
    def progress(self):
        with self.lock:return len(self.pending)
    def enable(self):
        with self.lock:
            if self.profile is None:return 'profile_missing'
            if self.profile.model_sha!=self.backend.model_sha:return 'model_mismatch'
            self.mode='strict';self.revision+=1;self.pending=[];self.seen=set()
            return 'enabled'
    def disable(self):
        with self.lock:
            self.mode='off';self.revision+=1;self.pending=[];self.seen=set()
            self._clear_staged()
            return 'disabled'
    def begin_enrollment(self,consent=False):
        if consent is not True:return 'consent_required'
        with self.lock:
            self._clear_staged()
            self.pending=[];self.seen=set();self.mode='enroll';self.revision+=1
            return 'enrollment_started'
    def cancel_enrollment(self):
        self.disable();return 'enrollment_cancelled'
    def forget(self):
        with self.lock:
            self.disable()
            try:self.store.delete()
            except Exception:return 'storage_error'
            self.profile=None;self.load_status='missing'
            return 'profile_deleted'
    def _clear_staged(self):
        """Best-effort removal of this session's private candidate file."""
        staged=self._staged;self._staged=None
        if staged is not None:
            try:self.store.discard_staged(staged[1])
            except Exception:pass
    def open_session(self,session_id,device_token):
        with self.lock:
            if self.active_session is not None:self.active_session.invalid=True
            self.active_session=None
            if self.mode=='off':return None
            if type(session_id) is not int or session_id<1:raise ValueError('invalid_session')
            self.active_session=Session(self,session_id,device_token)
            return self.active_session
    def _enroll(self,session,vectors):
        """Preparation only: stage the fourth sample, never publish it."""
        with self.lock:
            if not session.valid():return 'session_invalid'
            if session.session_id in self.seen:return 'duplicate_sample'
            vec = vectors[0]
            if self.pending:
                # Every retained sample is an immutable anchor; don't drift towards an intruder.
                # Threshold 0.42 accommodates natural intonation/rhythm variances of same speaker
                scores = [float(np.dot(vec, a)) for a in self.pending]
                if any(s < 0.42 for s in scores):
                    return 'challenge_failed' if len(self.pending)==3 else 'enrollment_inconsistent'
            if len(self.pending)<3:
                self.pending.append(vec);self.seen.add(session.session_id)
                return 'challenge_required' if len(self.pending)==3 else 'enrollment_progress'
            profile=Profile(self.backend.model_sha,tuple(self.pending))
            self._clear_staged()
            try:staged=self.store.stage(profile)
            except Exception:return 'storage_error'
            self._staged=(profile,staged,session.session_id)
            return 'enrollment_ready'
    def commit_enrollment(self,session):
        """Linearization point: publish the staged profile or leave the old file intact."""
        with self.lock:
            if session is None or not session.valid():
                # Only this session's staging may be dropped: another session may
                # already be preparing its own fourth sentence.
                if session is not None and self._staged is not None and self._staged[2]==session.session_id:
                    self._clear_staged()
                return 'session_invalid'
            staged=self._staged
            if staged is None or staged[2]!=session.session_id:return 'storage_error'
            self._staged=None
            profile,name,_=staged
            try:self.store.commit_staged(name)
            except Exception:
                try:self.store.discard_staged(name)
                except Exception:pass
                return 'storage_error'
            self.profile=profile;self.load_status='loaded';self.enable()
            return 'enrolled'
    def discard_enrollment(self,session=None):
        with self.lock:
            if session is not None and self._staged is not None and self._staged[2]!=session.session_id:
                return
            self._clear_staged()


class Session:
    def __init__(self,controller,session_id,device_token):
        self.controller=controller
        self.session_id=session_id
        self.device_token=device_token
        self.revision=controller.revision
        self.mode=controller.mode
        self.profile=controller.profile
        self.local=threading.local()
        self.invalid=False
        self.device_check=None
    def valid(self):
        with self.controller.lock:
            if self.device_check is not None:
                try:
                    if self.device_check() is not self.device_token:self.invalid=True
                except Exception:self.invalid=True
            return not self.invalid and self.controller.revision==self.revision and self.controller.mode==self.mode
    def allows_write(self,session_id):
        return (type(session_id) is int and session_id==self.session_id
                and self.valid() and getattr(self.local,'approved',False) is True)
    def finish_segment(self):self.local.approved=False
    def commit_enrollment(self):
        """Publish this session's staged profile; a cancel that won first keeps the old one."""
        return self.controller.commit_enrollment(self)
    def discard_enrollment(self):
        self.controller.discard_enrollment(self)
    def process(self,audio,is_session_end,device_token):
        self.finish_segment()
        if not self.valid():return 'session_invalid'
        if device_token is not self.device_token:
            self.invalid=True;return 'device_changed'
        if self.mode=='enroll' and is_session_end is not True:return 'enrollment_use_hold'
        if not quality(audio,min_seconds=2.0 if self.mode=='enroll' else .8,
                       max_seconds=15. if self.mode=='enroll' else 120.):return 'quality_insufficient'
        # 登记只走原始音频，锚点条件和以前一致。
        if self.mode=='enroll':
            try:
                try:
                    vectors=self.controller.backend.embeddings(audio,split_windows=False)
                except TypeError:
                    vectors=self.controller.backend.embeddings(audio)
                if not vectors:raise ValueError('empty_embedding')
                vectors=[unit(v) for v in vectors]
            except ValueError as e:
                return 'quality_insufficient' if e.args==('quality_insufficient',) else 'model_error'
            except Exception:return 'model_error'
            if not self.valid():return 'session_invalid'
            # Enrollment only stages the profile; the engine publishes it at its own
            # publication point so a cancel that wins there keeps the previous profile.
            return self.controller._enroll(self,vectors)
        # 核验：原始 / 归一化 / 归一化+降噪 三套各算一次，取最高分。
        # 原始那套保住老档案原有的表现，另外两套专治小声和远场。
        try:
            centroid=self.profile.centroid
            variants=dict(verify_variants(audio))
        except Exception:return 'model_error'
        best=None
        detail=[]
        raw_centroid=None
        for tag in ('raw','norm','dn'):
            arr=variants.get(tag)
            if arr is None:continue
            try:
                try:
                    vectors=self.controller.backend.embeddings(arr,split_windows=True)
                except TypeError:
                    vectors=self.controller.backend.embeddings(arr)
                if not vectors:raise ValueError('empty_embedding')
                vectors=[unit(v) for v in vectors]
                main_c,cent_c,best_main,best_sub,eff=score_voiceprint(vectors,self.profile.anchors,centroid)
            except Exception:
                detail.append(f"{tag}=err")
                continue
            detail.append(f"{tag}={eff:.3f}")
            if tag=='raw':raw_centroid=cent_c
            if best is None or eff>best[0]:
                best=(eff,tag,main_c,cent_c,best_main,best_sub)
            if best[0] >= ACCEPT:
                break          # 已经确定通过，省掉后面两版的模型时间
            if not self.valid():return 'session_invalid'
        if best is None:return 'model_error'
        effective_score,tag,main_score,centroid_score,best_main,best_sub=best
        try:
            print(f"[Voiceprint] 说话者核验: main={main_score:.3f}, effective={effective_score:.3f} "
                  f"(阈值: REJECT={REJECT}, ACCEPT={ACCEPT}) 版本={tag} {' '.join(detail)} "
                  f"锚点 best={best_main:.3f} sub={best_sub:.3f} 旧算法={raw_centroid if raw_centroid is not None else centroid_score:.3f}", flush=True)
        except Exception:return 'model_error'
        if effective_score < REJECT:return 'rejected'
        # 灰度区（REJECT~ACCEPT）：短句 embedding 不稳定，分数常在 0.50-0.55 晃，
        # 这里放行但标记 uncertain，由上层提示“已输入（请核对）”；
        # 低于 REJECT 的旁人声音依旧硬拦，不许写进目标框。
        if effective_score < ACCEPT:
            self.local.approved=True
            return 'uncertain'
        self.local.approved=True
        return 'accepted'

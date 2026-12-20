"""AKM S4 ULTIMATE S1 engine port. Same analysis at all four recovery levels."""
import json, random
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional, Sequence

BIG, SMALL, LEVEL_LIMIT = "BIG", "SMALL", 4

def digit(row):
    if not isinstance(row, dict): return None
    raw = "".join(c for c in str(row.get("number", row.get("result", row.get("openNumber", ""))) or "") if c.isdigit())
    return int(raw[-1]) if raw and 0 <= int(raw[-1]) <= 9 else None

def issue_of(row):
    if not isinstance(row, dict): return None
    v = row.get("issueNumber", row.get("issue", row.get("period")))
    return str(v) if v is not None else None

def side(n): return BIG if n >= 5 else SMALL

@dataclass
class Prediction:
    issue: str
    side: str
    digit: int
    level: int
    confidence: float
    score_big: float
    score_small: float
    analysis: dict[str, Any]
    created_at: str

@dataclass
class CycleState:
    level: int = 1
    wins: int = 0
    losses: int = 0
    cycles_completed: int = 0
    last_issue: Optional[str] = None
    last_prediction: Optional[dict[str, Any]] = None
    stopped_after_level_four: bool = False

class HybridEngine:
    """HTML S1 vote engine plus API-trend digit scoring; levels only track recovery."""
    def __init__(self, state_path=None, seed=None):
        self.rng = random.Random(seed)
        self.state_path = Path(state_path) if state_path else None
        self.state = CycleState()
        self.metrics = Counter()
        self.outcomes = []
        self._load_state()

    @property
    def level(self): return self.state.level

    def _load_state(self):
        if not self.state_path or not self.state_path.exists(): return
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
            self.state = CycleState(**raw.get("state", {}))
            self.metrics.update(raw.get("metrics", {}))
            self.outcomes = list(raw.get("outcomes", []))[-500:]
        except (OSError, ValueError, TypeError): self.metrics["state_load_errors"] += 1

    def _save_state(self):
        if not self.state_path: return
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_path.with_suffix(self.state_path.suffix + ".tmp")
            tmp.write_text(json.dumps({"state":asdict(self.state),"metrics":dict(self.metrics),"outcomes":self.outcomes[-500:]}, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.state_path)
        except OSError: self.metrics["state_save_errors"] += 1

    def reset_cycle(self):
        self.state.level = 1
        self.state.stopped_after_level_four = False
        self.state.last_prediction = None
        self._save_state()

    @staticmethod
    def _history(rows):
        out, seen = [], set()
        for row in rows:
            n, issue = digit(row), issue_of(row)
            if n is None or (issue and issue in seen): continue
            if issue: seen.add(issue)
            out.append({"number":n,"issueNumber":issue or "----"})
        return out[:120]

    @staticmethod
    def _pattern(nums):
        if len(nums) < 3: return None
        prefix = "".join("B" if n >= 5 else "S" for n in nums[:min(len(nums),11)])
        matches = []
        # The source Uint16Array contains the 64 values 4095 through 4032.
        for value in range(4095,4031,-1):
            pat = "".join("B" if value & (1 << bit) else "S" for bit in range(11,-1,-1))
            if pat.startswith(prefix) and len(prefix) < 12: matches.append(pat[len(prefix)])
        if not matches: return None
        b, s = matches.count("B"), matches.count("S")
        return (BIG if b >= s else SMALL, min(95,55+round(max(b,s)/len(matches)*40)))

    @staticmethod
    def _rifu(hist, counter):
        if not hist: return BIG,70
        seq = [side(x["number"]) for x in hist]
        last, pc = seq[-1], counter+1
        pred, conf = None,72
        if pc >= 5:
            pred, conf = (BIG if seq[-8:].count(BIG)>=4 else SMALL),88
        if pred is None and len(seq)>=5:
            run=0
            for x in reversed(seq):
                if x==last: run+=1
                else: break
            if run>=5: pred,conf=last,92
        if pred is None and len(seq)>=3:
            if seq[-3:]==[BIG,SMALL,BIG]: pred,conf=BIG,84
            elif seq[-3:]==[SMALL,BIG,SMALL]: pred,conf=SMALL,84
        if pred is None and len(seq)>=7 and all(seq[i]!=seq[i-1] for i in range(1,7)):
            pred,conf=seq[-1],90
        if pred is None:
            count=seq[-5:].count(BIG)
            pred=SMALL if count>=4 else BIG if count<=1 else (SMALL if last==BIG else BIG)
            conf=76
        return pred,conf

    @staticmethod
    def _ultimate(periods):
        if len(periods)<8: return BIG,60
        sc={BIG:0.0,SMALL:0.0}; seq=[p["side"] for p in periods]; a=seq[:5]
        if a[0]==a[4] and a[1]==a[3]: sc[SMALL if a[0]==BIG else BIG]+=4.5
        longest=run=1
        for i in range(1,len(seq)):
            run=run+1 if seq[i]==seq[i-1] else 1
            longest=max(longest,run)
        if longest>=4: sc[SMALL if seq[0]==BIG else BIG]+=4 if longest>=6 else 2
        last=seq[-5:]
        if all(last[i]!=last[i-1] for i in range(1,5)): sc[SMALL if last[-1]==BIG else BIG]+=3
        if last[0]==last[1] and last[3]==last[4] and last[0]==last[4]: sc[last[0]]+=3
        fib=sum((1 if p["number"]>=5 else -1)*[8,5,3,2,1,1,0,0][i] for i,p in enumerate(periods[:8]))
        sc[BIG if fib>0 else SMALL]+=2
        d=abs(sc[BIG]-sc[SMALL])
        conf=95 if d>=5 else 90 if d>=4 else 85 if d>=3 else 78 if d>=2 else 70
        return (BIG if sc[BIG]>=sc[SMALL] else SMALL),conf

    @staticmethod
    def _ratio(periods):
        if len(periods)<20: return None
        ratio=sum(p["number"]>=5 for p in periods[:30])/30
        return (SMALL if ratio>=.5 else BIG,min(95,round(70+abs(ratio-.5)*60)))

    @staticmethod
    def _two_level(periods):
        if len(periods)<6: return None
        seq=[p["side"] for p in periods[:10]]; pair=seq[:2]
        if pair[0]==pair[1]:
            matches=wins=0
            for i in range(len(seq)-3):
                if seq[i]==seq[i+1]==pair[0]:
                    matches+=1
                    if i+2<len(seq) and seq[i+2]==seq[i]: wins+=1
            return pair[0],92 if matches>=2 and wins>=1 else 78
        if len(seq)>=4 and all(seq[i]!=seq[i-1] for i in range(1,4)):
            return (SMALL if seq[0]==BIG else BIG),85
        return seq[0],72

    @staticmethod
    def _number(hist, predicted_side, target_issue):
        candidates=list(range(5)) if predicted_side==SMALL else list(range(5,10))
        nums=[x["number"] for x in hist[:20]]
        if not nums: return random.choice(candidates)
        last=nums[0]; prev=nums[1] if len(nums)>1 else last
        transitions=Counter(nums[i-1] for i in range(1,len(nums)) if nums[i]==last)
        odd=sum(n%2 for n in nums[:5]); even=min(5,len(nums))-odd
        parity=0 if odd>=4 else 1 if even>=4 else (1 if last%2==0 else 0)
        steps=[abs(nums[i]-nums[i+1]) for i in range(min(5,len(nums)-1))]
        avg=sum(steps)/len(steps) if steps else 3
        tail=str(target_issue)[-2:]; pd=int(tail) if tail.isdigit() else 0
        def score(n):
            v=transitions[n]*3.4
            gap=nums.index(n) if n in nums else -1
            if gap==-1: v+=3.8
            elif 3<=gap<=9: v+=2.6+gap*.25
            elif gap==0: v-=3.2
            else: v+=gap*.4
            freq=nums[:12].count(n)
            v+=1.4 if freq==1 else 1.1 if freq==0 else -freq*.9
            if n%2==parity: v+=1.35
            v+=max(0,2-abs(abs(n-last)-avg)*.45)
            if n%5==(last+prev+pd)%5: v+=.75
            return v
        return max(candidates,key=score)

    def predict(self, rows: Sequence[Any], issue: str) -> Prediction:
        if self.state.stopped_after_level_four: self.reset_cycle()
        if not issue: raise ValueError("A target issue is required")
        if str(issue)==self.state.last_issue: raise ValueError("Duplicate issue: prediction already processed")
        hist=self._history(rows)
        if not hist: raise ValueError("No valid settled digits in API history")
        nums=[x["number"] for x in hist]
        periods=[{"number":n,"side":side(n),"period":h["issueNumber"]} for n,h in zip(nums[:30],hist[:30])]
        votes=[]
        pat=self._pattern(nums[:12])
        if pat: votes.append((pat[0],pat[1],"PATTERN"))
        r=self._rifu(hist[:12],int(self.metrics["period_counter_s1"]))
        self.metrics["period_counter_s1"]+=1
        votes.append((r[0],r[1],"RIFU"))
        u=self._ultimate(periods); votes.append((u[0],u[1],"ULTIMATE"))
        ratio=self._ratio(periods)
        if ratio: votes.append((ratio[0],ratio[1],"30-RATIO"))
        two=self._two_level(periods)
        if two: votes.append((two[0],two[1],"2-LEVEL-FIXED"))
        big=sum(c for s,c,_ in votes if s==BIG); small=sum(c for s,c,_ in votes if s==SMALL)
        total=big+small; chosen=BIG if big>=small else SMALL
        conf=min(99,round(max(big,small)/total*100)) if total else 70
        ball=self._number(hist,chosen,str(issue))
        analysis={"source":"AKM S4 ULTIMATE / S1 HYBRID","votes":[{"method":n,"side":s,"confidence":c} for s,c,n in votes],"score_big":big,"score_small":small,"sample_size":len(hist),"recent_digits":nums[:12]}
        result=Prediction(str(issue),chosen,ball,self.state.level,conf,float(big),float(small),analysis,datetime.now(timezone.utc).isoformat())
        self.state.last_issue=str(issue); self.state.last_prediction=asdict(result)
        self.metrics["predictions"]+=1; self.metrics[f"level_{self.state.level}_predictions"]+=1
        self._save_state()
        return result

    def resolve(self, won: bool, issue: Optional[str]=None):
        p=self.state.last_prediction
        if not p: raise ValueError("There is no pending prediction to resolve")
        if issue is not None and str(issue)!=str(p["issue"]): raise ValueError("Result issue does not match pending prediction")
        level_used=int(p["level"])
        rec={"issue":p["issue"],"level":level_used,"won":bool(won),"predicted_side":p["side"],"predicted_digit":p["digit"],"resolved_at":datetime.now(timezone.utc).isoformat()}
        self.outcomes.append(rec); self.outcomes=self.outcomes[-500:]; self.state.last_prediction=None
        if won:
            self.state.wins+=1; self.state.cycles_completed+=1; self.state.level=1; self.state.stopped_after_level_four=False; outcome="WIN_RESET_LEVEL_1"
        else:
            self.state.losses+=1
            if level_used>=LEVEL_LIMIT:
                self.state.level=1; self.state.stopped_after_level_four=True; outcome="LEVEL_4_LOSS_CYCLE_CLOSED"
            else:
                self.state.level=level_used+1; outcome=f"LOSS_ADVANCE_LEVEL_{self.state.level}"
        self.metrics["wins" if won else "losses"]+=1; self.metrics[f"level_{level_used}_{'wins' if won else 'losses'}"]+=1
        self._save_state()
        return {"outcome":outcome,"level_used":level_used,"next_level":self.state.level,"cycle_closed":self.state.stopped_after_level_four,"record":rec}

    def abandon_pending(self):
        if self.state.last_prediction:
            self.metrics["pending_abandoned_on_restart"]+=1; self.state.last_prediction=None; self._save_state()

    def report(self):
        total=self.state.wins+self.state.losses
        return {"level":self.state.level,"wins":self.state.wins,"losses":self.state.losses,"win_rate":round(self.state.wins/total,4) if total else None,"cycles_completed":self.state.cycles_completed,"metrics":dict(self.metrics),"recent_outcomes":self.outcomes[-20:]}

    def force_reset(self):
        self.state=CycleState(); self._save_state()

    def health(self):
        return {"ok":True,"engine":"akm-s4-s1-four-level","level":self.state.level,"pending":bool(self.state.last_prediction),"methods":["PATTERN","RIFU","ULTIMATE","30-RATIO","2-LEVEL-FIXED","API-TREND-DIGIT"]}

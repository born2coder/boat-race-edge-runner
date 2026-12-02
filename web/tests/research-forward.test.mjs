import test from "node:test";
import assert from "node:assert/strict";
import ts from "typescript";
import { readFile } from "node:fs/promises";
import { createRequire } from "node:module";
import { createHmac } from "node:crypto";
import { policy as p } from "./four-page/load-policy.mjs";
const require = createRequire(import.meta.url);
class UpstreamError extends Error {status=502;responseText="private response";resource="private resource";}
const compile=async path=>ts.transpileModule(await readFile(new URL(path,import.meta.url),"utf8"),{
  compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2022}}).outputText;
const routeJs=await compile("../app/api/internal/research-forward/route.ts"),payloadJs=await compile("../lib/research-forward-payload.ts");
function route(handler,writer={recordObservation:async()=>0,settleRecordedRace:async()=>0}) {
  const out={}; const resolve=name=> {
    if(name==="@/lib/four-page"||name==="./four-page")return p;
    if(name==="@/db/supabase")return {supabaseRequest:handler,SupabaseError:UpstreamError};
    if(name==="@/db/four-page-writer")return writer;
    if(name==="@/lib/four-page-source")return {observationsFromSavedRace:()=>[]};
    if(name==="@/lib/research-forward-payload"){const v={};new Function("exports","require",payloadJs)(v,resolve);return v;}
    return require(name);
  };new Function("exports","require",routeJs)(out,resolve);return out;
}
const body=()=>({date:p.jstDate(),observations:[],results:[],progress:{ended:0,remaining:0,confirming:0,cancelled:0}});
function request(value,wrong=false) {
  const raw=JSON.stringify(value),timestamp=String(Math.floor(Date.now()/1000)),nonce="1".repeat(32);
  const signature=createHmac("sha256","test-only").update(`${timestamp}.${nonce}.${raw}`).digest("hex");
  return new Request("http://localhost/api/internal/research-forward",{method:"POST",body:raw,headers:{
    "x-edge-timestamp":timestamp,"x-edge-nonce":nonce,"x-edge-signature":wrong ? "0".repeat(64):signature}});
}
test("forward admission authenticates, validates current date and caps before DB",async()=>{
  const old={secret:process.env.INGEST_SECRET,gate:process.env.RESEARCH_FOUR_PAGE_RECORDING};
  process.env.INGEST_SECRET="test-only";process.env.RESEARCH_FOUR_PAGE_RECORDING="1";
  try {
    let calls=0;const r=route(async()=>{calls++;throw Error("unexpected DB");});
    assert.equal((await r.POST(request(body(),true))).status,401);
    assert.equal((await r.POST(request({...body(),date:"2000-01-01"}))).status,400);
    assert.equal((await r.POST(request({...body(),observations:Array(25).fill({})}))).status,400);
    assert.equal(calls,0);
    process.env.RESEARCH_FOUR_PAGE_RECORDING="0";
    assert.equal((await r.POST(request(body()))).status,503);assert.equal(calls,0);
  } finally {for(const [key,value] of [["INGEST_SECRET",old.secret],["RESEARCH_FOUR_PAGE_RECORDING",old.gate]])value===undefined?delete process.env[key]:process.env[key]=value;}
});
test("forward success meters CPU and failure permanently completes lease as failed",async()=>{
  const old={secret:process.env.INGEST_SECRET,gate:process.env.RESEARCH_FOUR_PAGE_RECORDING};
  process.env.INGEST_SECRET="test-only";process.env.RESEARCH_FOUR_PAGE_RECORDING="1";
  try {
    const calls=[];let fail=false;
    const r=route(async(path,init)=>{
      calls.push({path,body:JSON.parse(init.body)});
      if(path==="rpc/four_page_flow_begin")return "accepted";
      if(path.startsWith("four_page_feed_status")&&fail)throw Error("DB unavailable");
      if(path==="rpc/four_page_flow_end")return !JSON.parse(init.body).p_failed;
      return null;
    });
    const response=await r.POST(request(body()));assert.equal(response.status,200);
    assert.equal(calls.at(-1).body.p_failed,false);assert.ok(calls.at(-1).body.p_cpu_ms>=0);
    fail=true;assert.equal((await r.POST(request(body()))).status,503);
    assert.equal(calls.at(-1).path,"rpc/four_page_flow_end");assert.equal(calls.at(-1).body.p_failed,true);
  } finally {for(const [key,value] of [["INGEST_SECRET",old.secret],["RESEARCH_FOUR_PAGE_RECORDING",old.gate]])value===undefined?delete process.env[key]:process.env[key]=value;}
});
test("rejected admission reports its reason without writes or lease completion",async()=>{
  const old={secret:process.env.INGEST_SECRET,gate:process.env.RESEARCH_FOUR_PAGE_RECORDING};
  process.env.INGEST_SECRET="test-only";process.env.RESEARCH_FOUR_PAGE_RECORDING="1";
  const originalWarn=console.warn;const logs=[];console.warn=value=>logs.push(JSON.parse(value));
  try {
    for(const admission of ["rate_limited","busy","paused"]) {
      const calls=[];
      const r=route(async path=>{calls.push(path);return path==="rpc/four_page_flow_begin"?admission:null;},
        {recordObservation:async()=>{throw Error("unexpected write");},settleRecordedRace:async()=>{throw Error("unexpected settlement");}});
      const response=await r.POST(request(body()));
      assert.equal(response.status,admission==="paused"?503:429);
      assert.deepEqual(await response.json(),{status:admission});
      assert.equal(response.headers.get("Retry-After"),admission==="rate_limited"?"40":null);
      assert.deepEqual(calls,["ingestion_nonces","rpc/four_page_flow_begin"]);
      assert.deepEqual(logs.at(-1),{event:"research_forward_admission_rejected",status:admission,
        observationCount:0,resultCount:0});
    }
  } finally {
    console.warn=originalWarn;
    for(const [key,value] of [["INGEST_SECRET",old.secret],["RESEARCH_FOUR_PAGE_RECORDING",old.gate]])value===undefined?delete process.env[key]:process.env[key]=value;
  }
});

test("flow errors identify the failing stage without leaking upstream data or retrying",async()=>{
  const old={secret:process.env.INGEST_SECRET,gate:process.env.RESEARCH_FOUR_PAGE_RECORDING};
  process.env.INGEST_SECRET="test-only";process.env.RESEARCH_FOUR_PAGE_RECORDING="1";
  const originalError=console.error;const logs=[];console.error=value=>logs.push(JSON.parse(value));
  try {
    for(const [path,stage,admitted] of [
      ["ingestion_nonces","nonce",false],["rpc/four_page_flow_begin","admission",false],
      ["four_page_feed_status?on_conflict=race_date","feed_status",true],
      ["rpc/four_page_flow_end","completion",true],
    ]) {
      const calls=[];logs.length=0;
      const r=route(async(resource,init)=>{
        const data=JSON.parse(init.body);calls.push({resource,data});
        if(resource===path&&!data.p_failed) {
          const error=new TypeError("sensitive credentials and payload");
          error.cause={code:"ECONNRESET",message:"sensitive upstream response"};
          throw error;
        }
        if(resource==="rpc/four_page_flow_begin")return "accepted";
        return true;
      });
      const response=await r.POST(request(body()));
      assert.equal(response.status,503);assert.deepEqual(await response.json(),{status:"flow_failed"});
      assert.deepEqual(logs,[{event:"research_forward_flow_failed",stage,admitted,errorType:"TypeError",
        upstreamStatus:null,networkCode:"ECONNRESET",observationCount:0,resultCount:0}]);
      assert.equal(calls.filter(c=>c.resource===path&&!c.data.p_failed).length,1);
      assert.equal(calls.filter(c=>c.data.p_failed).length,admitted?1:0);
      assert.ok(!JSON.stringify(logs).includes("sensitive"));
    }
    logs.length=0;
    const r=route(async()=>{const e=new Error("private");e.name="private name";e.cause={code:"private code"};throw e;});
    await r.POST(request(body()));
    assert.equal(logs[0].errorType,"UnknownError");assert.equal(logs[0].networkCode,null);
    assert.ok(!JSON.stringify(logs).includes("private"));
  } finally {
    console.error=originalError;
    for(const [key,value] of [["INGEST_SECRET",old.secret],["RESEARCH_FOUR_PAGE_RECORDING",old.gate]])value===undefined?delete process.env[key]:process.env[key]=value;
  }
});

test("upstream status is logged before a failed cleanup without exposing response details",async()=>{
  const old={secret:process.env.INGEST_SECRET,gate:process.env.RESEARCH_FOUR_PAGE_RECORDING};
  process.env.INGEST_SECRET="test-only";process.env.RESEARCH_FOUR_PAGE_RECORDING="1";
  const originalError=console.error;const logs=[];console.error=value=>logs.push(JSON.parse(value));
  try {
    const r=route(async(path,init)=>{
      if(path==="rpc/four_page_flow_begin")return "accepted";
      if(path.startsWith("four_page_feed_status"))throw new UpstreamError("private message");
      if(path==="rpc/four_page_flow_end") {
        assert.equal(logs.length,1);assert.equal(JSON.parse(init.body).p_failed,true);
        throw new Error("private cleanup failure");
      }
      return null;
    });
    assert.equal((await r.POST(request(body()))).status,503);
    assert.deepEqual(logs,[{event:"research_forward_flow_failed",stage:"feed_status",admitted:true,
      errorType:"SupabaseError",upstreamStatus:502,networkCode:null,observationCount:0,resultCount:0}]);
    assert.ok(!JSON.stringify(logs).includes("private"));
  } finally {
    console.error=originalError;
    for(const [key,value] of [["INGEST_SECRET",old.secret],["RESEARCH_FOUR_PAGE_RECORDING",old.gate]])value===undefined?delete process.env[key]:process.env[key]=value;
  }
});

test("only an empty heartbeat whose nonce write times out can be deferred",async()=>{
  const old={secret:process.env.INGEST_SECRET,gate:process.env.RESEARCH_FOUR_PAGE_RECORDING};
  process.env.INGEST_SECRET="test-only";process.env.RESEARCH_FOUR_PAGE_RECORDING="1";
  const originalError=console.error;console.error=()=>{};
  try {
    const result = {
      raceId:"BR:20261008:01:01",
      result:{cancelled:false,refundedLanes:[],combination:"1-2-3",payoutPer100Yen:100,
        unsupported:false,confirmedAt:new Date().toISOString()},
    };
    for (const [failAt,value,status] of [
      ["ingestion_nonces",body(),"heartbeat_nonce_timeout"],
      ["ingestion_nonces",{...body(),results:[result]},"flow_failed"],
      ["rpc/four_page_flow_begin",body(),"flow_failed"],
    ]) {
      const calls=[];
      const r=route(async path=>{
        calls.push(path);
        if(path===failAt)throw new DOMException("mock timeout","TimeoutError");
        return null;
      });
      const response=await r.POST(request(value));
      assert.equal(response.status,503);
      assert.deepEqual(await response.json(),{status});
      assert.deepEqual(calls,failAt==="ingestion_nonces"?[failAt]:["ingestion_nonces",failAt]);
    }
  } finally {
    console.error=originalError;
    for(const [key,value] of [["INGEST_SECRET",old.secret],["RESEARCH_FOUR_PAGE_RECORDING",old.gate]])value===undefined?delete process.env[key]:process.env[key]=value;
  }
});

test("an observation-only control read times out before admission or research writes", async (t) => {
  const secret = process.env.INGEST_SECRET, gate = process.env.RESEARCH_FOUR_PAGE_RECORDING;
  process.env.INGEST_SECRET = "test-only";
  process.env.RESEARCH_FOUR_PAGE_RECORDING = "1";
  t.after(() => {
    if (secret === undefined) delete process.env.INGEST_SECRET;
    else process.env.INGEST_SECRET = secret;
    if (gate === undefined) delete process.env.RESEARCH_FOUR_PAGE_RECORDING;
    else process.env.RESEARCH_FOUR_PAGE_RECORDING = gate;
  });
  const value = body(), now = new Date().toISOString();
  value.observations = [{
    race_id: `BR:${value.date.replaceAll("-", "")}:21:04`, race_date: value.date,
    venue_code: "21", venue: "芦屋", race_no: 4, start_at: now, receipt: now,
    snapshot: {
      snapshot_id: "mock", version: p.MODEL_VERSION, phase: "t10", observed_at: now, computed_at: now,
      request_started_at: now, official_update_time: "", minutes_before: 10,
      combinations: Array(120).fill("1-2-3"), odds: Array(120).fill(10), morning: Array(120).fill(0.01),
      exhibition: null, exhibition_source_ready_at: null,
    },
  }];
  const calls = [];
  const control = { approved_since: now, recording_enabled: true, settings: p.DEFAULT_RULE };
  let timedOut = true;
  const r = route(async path => {
    calls.push(path);
    return path === "rpc/four_page_flow_begin" ? "accepted" : true;
  }, {
    readRecordingControl: async () => {
      calls.push("control");
      if (timedOut) throw new DOMException("test timeout", "TimeoutError");
      return control;
    },
    recordObservation: async (_observation, config) => {
      assert.equal(config, control);
      calls.push("record");
      return 0;
    },
  });
  let response = await r.POST(request(value));
  assert.equal(response.status, 503);
  assert.deepEqual(await response.json(), { status: "recording_control_timeout" });
  assert.deepEqual(calls, ["ingestion_nonces", "control"]);
  timedOut = false;
  calls.length = 0;
  response = await r.POST(request(value));
  assert.equal(response.status, 200);
  assert.deepEqual(calls, ["ingestion_nonces", "control", "rpc/four_page_flow_begin", "record",
    "four_page_feed_status?on_conflict=race_date", "rpc/four_page_flow_end"]);
});

// Per-request helper. Credentials only arrive over stdin, never in argv or logs.
#![allow(dead_code)]
mod storage;
mod protocol_client;
mod providers {
    #[derive(Clone)]
    pub struct ProviderId;
    impl ProviderId {
        pub fn muse() -> Self { Self }
        pub fn as_str(&self) -> &'static str { "muse" }
    }
}
mod platform {
    pub fn new_reqwest_client_builder() -> reqwest::ClientBuilder {
        if rustls::crypto::CryptoProvider::get_default().is_none() {
            let _ = rustls::crypto::ring::default_provider().install_default();
        }
        reqwest::Client::builder().no_proxy().redirect(reqwest::redirect::Policy::none())
    }
    pub fn new_reqwest_client_builder_with_alpn(_: bool) -> reqwest::ClientBuilder { new_reqwest_client_builder() }
}
mod extensions {
    // No Studio process owns any approvals in this isolated helper.
    pub fn is_studio_manual_approval(_: &str, _: Option<&str>) -> bool { false }
}
mod proxy_bridge {
    use tokio::{io::{AsyncReadExt, AsyncWriteExt},net::TcpStream};
    use url::Url;
    pub fn is_dynamic_rotating_proxy(_: &Url) -> bool { false }
    pub fn resolve_local_http_proxy(u: &Url) -> Result<Url,String> {
        if u.scheme() != "http" || u.host_str()!=Some("127.0.0.1") || u.port().is_none() {
            return Err("需要本机账号代理转发端口".into())
        }
        Ok(u.clone())
    }
    pub use resolve_local_http_proxy as resolve_media_http_proxy;
    pub async fn connect_proxied_tcp(proxy: Option<&Url>, host:&str, port:u16) -> Result<TcpStream,String> {
        let connect = async {
            let Some(u) = proxy else { return TcpStream::connect((host,port)).await.map_err(|e|e.to_string()) };
            let local = resolve_local_http_proxy(u)?;
            let mut stream = TcpStream::connect(("127.0.0.1",local.port().unwrap())).await.map_err(|e|e.to_string())?;
            stream.write_all(format!("CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n\r\n").as_bytes()).await.map_err(|e|e.to_string())?;
            let mut head=Vec::new();
            while head.len()<16384 {
                head.push(stream.read_u8().await.map_err(|e|e.to_string())?);
                if head.ends_with(b"\r\n\r\n") {
                    if head.starts_with(b"HTTP/1.1 200 ") || head.starts_with(b"HTTP/1.0 200 ") {return Ok(stream)}
                    break
                }
            }
            Err("账号代理 CONNECT 失败".into())
        };
        tokio::time::timeout(std::time::Duration::from_secs(15),connect).await.map_err(|_|"代理连接超时".to_string())?
    }
}
mod muse {
    include!("protocol_muse.rs");
    use serde_json::json;
    pub async fn request(v: Value) -> Result<Value,String> {
        if !matches!(v["action"].as_str(), Some("list"|"history"|"send")) { return Err("未知请求".into()); }
        let cookies=v["cookie"].as_str().filter(|s|!s.is_empty()).ok_or("缺少 Muse 登录信息")?;
        let proxy=v["proxy"].as_str().map(url::Url::parse).transpose().map_err(|_|"代理地址无效")?;
        let proxy=proxy.as_ref();
        let client=build_protocol_http_client(proxy,30)?;
        let mut conn=match connect_muse_noise(&client,proxy,cookies).await {
            ProtocolOutcome::Ok(c)=>c,
            ProtocolOutcome::NeedsAuth(e)=>return Ok(json!({"auth":true,"error":e})),
            ProtocolOutcome::FallbackWebView(e)=>return Err(e),
            _=>return Err("登录需要确认".into())
        };
        let session=v["session"].as_str().filter(|s|!s.is_empty());
        match v["action"].as_str() {
            Some("list"|"history")=>{
                let list=v["action"]=="list";
                let path=if list {"/api/session/list".to_owned()} else {muse_history_path_with_limit(session,200)};
                let (code,raw)=conn.unary_json(SERVICE_DAEMON,"GET",&path,&[],Duration::from_secs(20)).await?;
                if !(200..300).contains(&code){return Err(format!("Muse HTTP {code} · {}",format_muse_fs_error_detail(&raw)))}
                let data=unwrap_muse_api_result(&raw)?;
                if !list {return Ok(json!({"history":data}))}
                let rows=data.get("sessions").or_else(||data.pointer("/data/sessions")).unwrap_or(data).as_array().ok_or("Muse 未返回会话列表")?;
                let sessions:Vec<_>=rows.iter().filter(|r| r["deleted"]!=true && r["archived"]!=true).filter_map(|r| {
                    let sid=extract_muse_session_id(r)?;
                    Some(json!({"id":sid,"title":r["title"]}))
                }).collect();
                Ok(json!({"sessions":sessions}))
            }
            Some("send")=>{
                let prompt=v["text"].as_str().ok_or("消息不能为空")?;
                let sid=match session {Some(s)=>s.to_string(),None=>start_isolated_muse_session_on_conn(&mut conn,&prompt.chars().take(40).collect::<String>()).await?};
                println!("{}",json!({"session":sid}));
                let (tx,mut rx)=tokio::sync::mpsc::unbounded_channel::<String>();
                let output=tokio::spawn(async move {while let Some(text)=rx.recv().await {println!("{}",json!({"progress":text}));}});
                let reply=send_on_connected_muse(&mut conn,proxy,cookies,Some(&sid),prompt,&[],Some(tx),None,None).await;
                let _=output.await;
                match reply {
                    ProtocolOutcome::Ok(r)=>Ok(json!({"text":r.text,"media":r.media})),
                    ProtocolOutcome::NeedsAuth(e)=>Ok(json!({"auth":true,"error":e})),
                    ProtocolOutcome::NeedsApproval{partial_text,..}=>Ok(json!({"text":partial_text,"error":"Muse 需要操作确认，请在官网会话中查看并手动批准"})),
                    ProtocolOutcome::FallbackWebView(e)=>Err(e)
                }
            }
            _=>Err("未知请求".into())
        }
    }
}
#[tokio::main(flavor="current_thread")]
async fn main(){

    let result=match serde_json::from_reader(std::io::stdin().lock()) {
        Ok(input)=>muse::request(input).await,
        Err(_)=>Err("无效请求".into())
    };
    println!("{}",result.unwrap_or_else(|e|serde_json::json!({"error":e})));
}


(function(){
  var root=document.documentElement, button=document.querySelector('button');
  var enter=root.requestFullscreen||root.webkitRequestFullscreen||root.webkitRequestFullScreen;
  var exit=document.exitFullscreen||document.webkitExitFullscreen||document.webkitCancelFullScreen;
  var timer,lock;
  function full(){return document.fullscreenElement||document.webkitFullscreenElement||document.webkitIsFullScreen;}
  function hide(){root.classList.add('clean');}
  function show(label){
    clearTimeout(timer);
    button.textContent=label||(full()?'전체화면 종료':'⛶  전체화면');
    root.classList.remove('clean');
    timer=setTimeout(hide,4000);
  }
  function awake(){
    if(navigator.wakeLock && !document.hidden && !lock){
      navigator.wakeLock.request('screen').then(function(token){
        lock=token;
        token.addEventListener('release',function(){lock=null;});
      }).catch(function(){});
    }
  }
  function fallback(){show('브라우저 메뉴에서 전체화면을 선택해 주세요');}
  function toggle(){
    if(full()){
      if(exit)exit.call(document);
      return;
    }
    hide();
    if(!enter){fallback();return;}
    try {
      var request=enter.call(root);
      if(request && request.catch)request.catch(fallback);
    } catch(e){fallback();}
  }
  function changed(){if(full()){hide();awake();}else show();}
  document.addEventListener('fullscreenchange',changed);
  document.addEventListener('webkitfullscreenchange',changed);
  document.addEventListener('visibilitychange',awake);
  document.addEventListener('click',function(e){
    if(full() && e.target!==button){show();return;}
    toggle();
  });
  document.addEventListener('keydown',function(e){
    if((e.key==='Enter'||e.key===' '||e.keyCode===13)&&!e.repeat){e.preventDefault();toggle();}
  });
  show();awake();
})();

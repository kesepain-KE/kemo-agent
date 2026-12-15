export const contextPanelMessages = `
查看上下文与运行状态|View context and run status|Ver contexto y ejecución|Voir le contexte et l’exécution|Kontext und Laufstatus|Ver contexto e execução|Контекст и состояние запуска|コンテキストと実行状況|컨텍스트 및 실행 상태 보기
模型与思考档位|Model and reasoning level|Modelo y razonamiento|Modèle et raisonnement|Modell und Denkstufe|Modelo e raciocínio|Модель и уровень рассуждения|モデルと推論レベル|모델 및 추론 수준
未读取模型|Model not loaded|Modelo sin cargar|Modèle non chargé|Modell nicht geladen|Modelo não carregado|Модель не загружена|モデル未取得|모델을 불러오지 못함
未配置兼容端点|No compatible endpoint configured|Sin endpoint compatible|Aucun point de terminaison compatible|Kein kompatibler Endpunkt|Sem endpoint compatível|Совместимый адрес не задан|互換エンドポイント未設定|호환 엔드포인트 미설정
有效输入容量占用|Effective input usage|Uso de entrada efectiva|Utilisation de l’entrée effective|Effektive Eingabeauslastung|Uso da entrada efetiva|Занято полезного ввода|有効入力の使用率|유효 입력 사용률
{value}% · 按有效输入计算|{value}% of effective input|{value}% de la entrada efectiva|{value} % de l’entrée effective|{value} % der nutzbaren Eingabe|{value}% da entrada efetiva|{value}% полезного ввода|有効入力の {value}%|유효 입력의 {value}%
已到压缩阈值|Compression threshold reached|Umbral de compresión alcanzado|Seuil de compression atteint|Kompressionsschwelle erreicht|Limite de compactação atingido|Достигнут порог сжатия|圧縮しきい値に到達|압축 임계값 도달
距阈值 {value}|{value} until threshold|Faltan {value} para el umbral|Encore {value} avant le seuil|Noch {value} bis zur Schwelle|Faltam {value} para o limite|До порога: {value}|しきい値まで {value}|임계값까지 {value}
上下文参数暂不可用|Context parameters unavailable|Parámetros de contexto no disponibles|Paramètres de contexte indisponibles|Kontextparameter nicht verfügbar|Parâmetros de contexto indisponíveis|Параметры контекста недоступны|コンテキスト設定を取得できません|컨텍스트 매개변수를 사용할 수 없습니다
仅压缩历史，固定提示词、工具定义和动态状态另计。目标随当前历史变化，实际摘要可能略高于目标。|Only history is compressed. Fixed prompts, tool definitions and dynamic state count separately. The target varies with history; the summary may be slightly longer.|Solo se comprime el historial. Las instrucciones fijas, herramientas y estado dinámico se cuentan aparte. El objetivo varía con el historial y el resumen puede superarlo ligeramente.|Seul l’historique est compressé. Instructions fixes, outils et état dynamique sont comptés à part. La cible dépend de l’historique et le résumé peut la dépasser légèrement.|Nur der Verlauf wird komprimiert. Feste Prompts, Werkzeuge und dynamischer Zustand zählen separat. Das Ziel hängt vom Verlauf ab, die Zusammenfassung kann etwas länger sein.|Só o histórico é compactado. Instruções fixas, ferramentas e estado dinâmico contam à parte. A meta varia com o histórico e o resumo pode ultrapassá-la um pouco.|Сжимается только история. Постоянные инструкции, описания инструментов и состояние учитываются отдельно. Цель зависит от истории; сводка может быть чуть длиннее.|履歴のみを圧縮し、固定プロンプト、ツール定義、動的状態は別に集計します。目標は履歴に応じて変わり、要約が少し上回ることがあります。|기록만 압축합니다. 고정 프롬프트, 도구 정의, 동적 상태는 별도로 계산합니다. 목표는 기록에 따라 달라지며 요약이 조금 더 길 수 있습니다.
新会话 · 系统提示词已就绪|New session · System prompt ready|Nueva sesión · Instrucciones listas|Nouvelle session · Instructions prêtes|Neue Sitzung · Systemprompt bereit|Nova sessão · Instruções prontas|Новый сеанс · Инструкции готовы|新規セッション · システムプロンプト準備完了|새 세션 · 시스템 프롬프트 준비됨
系统提示词数据注入策略|System prompt data policy|Política de datos del sistema|Règles de données du prompt système|Datenregeln für Systemprompt|Política de dados do prompt do sistema|Правила данных системной инструкции|システムプロンプトのデータ挿入方針|시스템 프롬프트 데이터 삽입 정책
数据注入策略|Data inclusion policy|Política de inclusión de datos|Règles d’inclusion des données|Dateneinbindung|Política de inclusão de dados|Правила включения данных|データ挿入方針|데이터 삽입 정책
当前用户配置 · 只读|Current profile · Read-only|Perfil actual · Solo lectura|Profil actif · Lecture seule|Aktuelles Profil · Schreibgeschützt|Perfil atual · Somente leitura|Текущий профиль · Только чтение|現在の設定 · 読み取り専用|현재 프로필 · 읽기 전용
感知数据注入情况|Perception data|Datos de percepción|Données de perception|Wahrnehmungsdaten|Dados de percepção|Данные восприятия|感知データ|감지 데이터
拓展数据注入情况|Extension data|Datos de extensiones|Données des extensions|Erweiterungsdaten|Dados de extensões|Данные расширений|拡張データ|확장 데이터
Token 占用概览|Token usage|Uso de tokens|Utilisation des tokens|Tokenverbrauch|Uso de tokens|Расход токенов|トークン使用状況|토큰 사용량
运行时估算|Runtime estimate|Estimación en ejecución|Estimation à l’exécution|Laufzeitschätzung|Estimativa em execução|Оценка среды|実行時の推定|런타임 추정치
Provider 参考|Provider estimate|Estimación del proveedor|Estimation du fournisseur|Anbieterangabe|Estimativa do provedor|Оценка провайдера|プロバイダー参考値|제공자 참고값
当前输入窗口|Current input window|Ventana de entrada|Fenêtre d’entrée|Aktuelles Eingabefenster|Janela de entrada|Текущее окно ввода|現在の入力ウィンドウ|현재 입력 창
对话与摘要|Conversation and summary|Conversación y resumen|Discussion et résumé|Chat und Zusammenfassung|Conversa e resumo|Диалог и сводка|会話と要約|대화 및 요약
当前总占用|Total used|Total usado|Total utilisé|Gesamtbelegung|Total usado|Всего занято|合計使用量|총 사용량
容量上限|Capacity limit|Capacidad máxima|Capacité maximale|Kapazitätsgrenze|Capacidade máxima|Предел ёмкости|容量上限|용량 한도
配置窗口 · Token|Configured window · Tokens|Ventana configurada · Tokens|Fenêtre configurée · Tokens|Konfiguriertes Fenster · Token|Janela configurada · Tokens|Заданное окно · Токены|設定ウィンドウ · トークン|설정된 창 · 토큰
上下文容量|Context capacity|Capacidad de contexto|Capacité du contexte|Kontextkapazität|Capacidade de contexto|Объём контекста|コンテキスト容量|컨텍스트 용량
对话统计|Conversation stats|Estadísticas del chat|Statistiques de conversation|Chatstatistik|Estatísticas da conversa|Статистика диалога|会話統計|대화 통계
上下文与完整历史|Context and full history|Contexto e historial completo|Contexte et historique complet|Kontext und gesamter Verlauf|Contexto e histórico completo|Контекст и вся история|コンテキストと全履歴|컨텍스트 및 전체 기록
有效上下文|Active context|Contexto activo|Contexte actif|Aktiver Kontext|Contexto ativo|Активный контекст|有効コンテキスト|활성 컨텍스트
卡片|Cards|Tarjetas|Cartes|Karten|Cartões|Карточки|カード|카드
完整历史|Full history|Historial completo|Historique complet|Gesamter Verlauf|Histórico completo|Вся история|全履歴|전체 기록
整合次数|Integrations|Integraciones|Intégrations|Integrationen|Integrações|Объединения|統合回数|통합 횟수
次|times|veces|fois|Mal|vezes|раз|回|회
工具调用|Tool calls|Llamadas a herramientas|Appels d’outils|Werkzeugaufrufe|Chamadas de ferramentas|Вызовы инструментов|ツール呼び出し|도구 호출
任务与定时|Plans and schedules|Planes y horarios|Plans et tâches programmées|Pläne und Termine|Planos e agendamentos|Планы и расписание|計画とスケジュール|계획 및 일정
当前调度|Current schedule|Programación actual|Planification actuelle|Aktuelle Planung|Agenda atual|Текущее расписание|現在の予定|현재 일정
活跃任务计划|Active plans|Planes activos|Plans actifs|Aktive Pläne|Planos ativos|Активные планы|有効な計画|활성 계획
项|items|elementos|éléments|Einträge|itens|элементов|件|개
等待定时任务|Scheduled tasks waiting|Tareas programadas en espera|Tâches programmées en attente|Wartende Termine|Tarefas agendadas em espera|Ожидающие задачи|待機中の定期タスク|대기 중인 예약 작업
工具与子智能体|Tools and subagents|Herramientas y subagentes|Outils et sous-agents|Werkzeuge und Unteragenten|Ferramentas e subagentes|Инструменты и субагенты|ツールとサブエージェント|도구 및 하위 에이전트
能力启用状态|Capability status|Estado de capacidades|État des capacités|Funktionsstatus|Estado dos recursos|Состояние функций|機能の状態|기능 상태
启用工具|Enabled tools|Herramientas activas|Outils activés|Aktive Werkzeuge|Ferramentas ativas|Активные инструменты|有効なツール|활성 도구
个|total|en total|au total|gesamt|no total|всего|件|개
禁用工具|Disabled tools|Herramientas inactivas|Outils désactivés|Inaktive Werkzeuge|Ferramentas desativadas|Отключённые инструменты|無効なツール|비활성 도구
知识库状态|Knowledge base status|Estado de la base de conocimiento|État de la base de connaissances|Status der Wissensbasis|Estado da base de conhecimento|Состояние базы знаний|知識ベースの状態|지식 베이스 상태
当前注入范围|Included data|Datos incluidos|Données incluses|Einbezogene Daten|Dados incluídos|Включённые данные|挿入範囲|삽입 범위
启用知识|Enabled knowledge|Conocimiento activo|Connaissances activées|Aktives Wissen|Conhecimento ativo|Активные знания|有効な知識|활성 지식
禁用知识|Disabled knowledge|Conocimiento desactivado|Connaissances désactivées|Inaktives Wissen|Conhecimento desativado|Отключённые знания|無効な知識|비활성 지식
连接状态|Connection status|Estado de conexión|État de connexion|Verbindungsstatus|Estado da conexão|Состояние подключения|接続状態|연결 상태
已连接的外部消息模块|Connected messaging modules|Módulos de mensajería conectados|Modules de messagerie connectés|Verbundene Nachrichtenmodule|Módulos de mensagens conectados|Подключённые модули сообщений|接続済みの外部メッセージモジュール|연결된 외부 메시지 모듈
拓展与感知|Extensions and perception|Extensiones y percepción|Extensions et perception|Erweiterungen und Wahrnehmung|Extensões e percepção|Расширения и восприятие|拡張と感知|확장 및 감지
模块接入数量|Connected modules|Módulos conectados|Modules connectés|Verbundene Module|Módulos conectados|Подключённые модули|接続モジュール数|연결된 모듈 수
已接入拓展|Connected extensions|Extensiones conectadas|Extensions connectées|Verbundene Erweiterungen|Extensões conectadas|Подключённые расширения|接続済みの拡張|연결된 확장
已接入感知|Connected sensors|Sensores conectados|Capteurs connectés|Verbundene Sensoren|Sensores conectados|Подключённые датчики|接続済みのセンサー|연결된 센서
关闭运行状态|Close run status|Cerrar estado de ejecución|Fermer l’état d’exécution|Laufstatus schließen|Fechar estado da execução|Закрыть состояние запуска|実行状況を閉じる|실행 상태 닫기
全局搜索与命令|Global search and commands|Búsqueda global y comandos|Recherche globale et commandes|Globale Suche und Befehle|Busca global e comandos|Общий поиск и команды|全体検索とコマンド|전체 검색 및 명령
返回快捷指令|Back to shortcuts|Volver a atajos|Retour aux raccourcis|Zurück zu Kurzbefehlen|Voltar aos atalhos|К быстрым командам|ショートカットに戻る|바로 가기로 돌아가기
搜索斜杠指令…|Search slash commands…|Buscar comandos /…|Rechercher une commande /…|Slash-Befehle suchen…|Buscar comandos /…|Поиск команд /…|スラッシュコマンドを検索…|슬래시 명령 검색…
搜索对话操作、指令或页面…|Find chat actions, commands or pages…|Buscar acciones, comandos o páginas…|Rechercher des actions, commandes ou pages…|Aktionen, Befehle oder Seiten suchen…|Buscar ações, comandos ou páginas…|Найти действия, команды или страницы…|操作、コマンド、ページを検索…|대화 작업, 명령 또는 페이지 검색…
搜索斜杠指令|Search slash commands|Buscar comandos /|Rechercher une commande /|Slash-Befehle suchen|Buscar comandos /|Поиск команд /|スラッシュコマンドを検索|슬래시 명령 검색
搜索快捷指令|Search shortcuts|Buscar atajos|Rechercher un raccourci|Kurzbefehle suchen|Buscar atalhos|Поиск быстрых команд|ショートカットを検索|바로 가기 검색
斜杠指令参考|Slash command reference|Guía de comandos /|Guide des commandes /|Slash-Befehlsreferenz|Guia de comandos /|Справочник команд /|スラッシュコマンド一覧|슬래시 명령 안내
CLI 与外部消息链路使用的“/”指令|Slash commands for CLI and messaging channels|Comandos / de CLI y mensajería|Commandes / pour le terminal et la messagerie|Slash-Befehle für CLI und Nachrichten|Comandos / para CLI e mensagens|Команды / для CLI и внешних каналов|CLI と外部メッセージ用のコマンド|CLI 및 외부 메시지용 슬래시 명령
没有匹配的斜杠指令|No matching slash commands|Sin comandos / coincidentes|Aucune commande / correspondante|Keine passenden Slash-Befehle|Nenhum comando / correspondente|Команды / не найдены|一致するコマンドがありません|일치하는 슬래시 명령 없음
请先进入对话页面|Open a chat first|Abre un chat primero|Ouvrez d’abord une conversation|Zuerst einen Chat öffnen|Abra uma conversa primeiro|Сначала откройте чат|先に会話を開いてください|먼저 대화를 여세요
查看指令|View commands|Ver comandos|Voir les commandes|Befehle anzeigen|Ver comandos|Показать команды|コマンドを表示|명령 보기
查看斜杠指令|View slash commands|Ver comandos /|Voir les commandes /|Slash-Befehle anzeigen|Ver comandos /|Показать команды /|スラッシュコマンドを表示|슬래시 명령 보기
浏览 CLI 与外部消息链路使用的“/”指令|Browse slash commands for CLI and messaging channels|Ver comandos / de CLI y mensajería|Parcourir les commandes / du terminal et des canaux externes|Slash-Befehle für CLI und Nachrichten durchsuchen|Ver comandos / da CLI e de mensagens|Просмотр команд / для CLI и внешних каналов|CLI と外部メッセージのコマンドを確認|CLI 및 외부 메시지용 슬래시 명령 찾아보기
侧边栏功能|Sidebar features|Funciones laterales|Fonctions du volet|Seitenleistenfunktionen|Recursos da barra lateral|Функции боковой панели|サイドバー機能|사이드바 기능
没有匹配的快捷指令|No matching shortcuts|Sin atajos coincidentes|Aucun raccourci correspondant|Keine passenden Kurzbefehle|Nenhum atalho correspondente|Быстрые команды не найдены|一致するショートカットがありません|일치하는 바로 가기 없음
`

export const workspaceControlMessages = `
配置 Schema 版本|Schema versions|Versiones de esquema|Versions des schémas|Schemaversionen|Versões dos esquemas|Версии схем|スキーマのバージョン|스키마 버전
目标版本来自代码；记忆实际版本来自当前用户的数据库。|Targets come from the code. The current memory version comes from this profile’s database.|Los objetivos proceden del código y la versión actual de la base de datos del perfil.|Les cibles viennent du code, la version actuelle de la base du profil.|Ziele stammen aus dem Code, der Istwert aus der Profildatenbank.|Os alvos vêm do código e a versão atual do banco do perfil.|Целевые версии заданы в коде, текущая — в базе профиля.|目標はコード、現在の記憶バージョンはプロフィールのデータベースに基づきます。|목표는 코드에서, 현재 메모리 버전은 프로필 DB에서 가져옵니다.
配置结构版本|Configuration schema|Esquema de configuración|Schéma de configuration|Konfigurationsschema|Esquema de configuração|Схема конфигурации|設定スキーマ|설정 스키마
配置结构 Schema 版本|Configuration schema version|Versión del esquema de configuración|Version du schéma de configuration|Version des Konfigurationsschemas|Versão do esquema de configuração|Версия схемы конфигурации|設定スキーマのバージョン|설정 스키마 버전
卡片目标 Schema|Target card schema|Esquema de tarjetas objetivo|Schéma cible des cartes|Zielschema der Karten|Esquema alvo dos cartões|Целевая схема карточек|カードの目標スキーマ|카드 목표 스키마
记忆目标 Schema|Target memory schema|Esquema de memoria objetivo|Schéma cible de mémoire|Zielschema des Speichers|Esquema alvo da memória|Целевая схема памяти|記憶の目標スキーマ|메모리 목표 스키마
记忆实际 Schema|Current memory schema|Esquema de memoria actual|Schéma actuel de mémoire|Aktuelles Speicherschema|Esquema atual da memória|Текущая схема памяти|現在の記憶スキーマ|현재 메모리 스키마
当前框架代码声明的版本|Declared by the runtime|Declarada por el entorno|Déclarée par le moteur|Von der Laufzeit festgelegt|Declarada pelo sistema|Задана средой выполнения|ランタイムの宣言値|런타임 선언 버전
当前框架的迁移目标|Migration target|Objetivo de migración|Cible de migration|Migrationsziel|Destino da migração|Цель миграции|移行先|마이그레이션 목표
只读检查，不创建或升级记忆库|Read-only. Does not create or upgrade the database.|Solo lectura. No crea ni actualiza la base.|Lecture seule, sans création ni mise à niveau de la base.|Nur lesen, keine Erstellung oder Aktualisierung.|Somente leitura, sem criar ou atualizar o banco.|Только чтение, без создания или обновления базы.|読み取り専用。DB の作成・更新は行いません。|읽기 전용. DB를 만들거나 업그레이드하지 않습니다.
编辑 Provider 配置|Edit provider settings|Editar proveedor|Modifier le fournisseur|Anbieter konfigurieren|Configurar provedor|Настроить провайдера|プロバイダー設定を編集|공급자 설정 편집
界面语言加载失败，暂时使用简体中文。请刷新页面重试。|Language failed to load. Using Simplified Chinese. Refresh to retry.|No se cargó el idioma. Se usará chino simplificado. Actualiza la página.|Langue indisponible. Chinois simplifié utilisé. Actualisez la page.|Sprache nicht geladen. Vorläufig vereinfachtes Chinesisch. Seite neu laden.|Falha ao carregar o idioma. Usando chinês simplificado. Atualize a página.|Язык не загружен. Временно выбран китайский. Обновите страницу.|言語を読み込めません。簡体字中国語で表示します。再読み込みしてください。|언어를 로드하지 못했습니다. 중국어 간체로 표시합니다. 새로고침하세요.
在左侧选择文件查看内容，可点击放大预览。|Select a file on the left. Click the preview to enlarge it.|Selecciona un archivo y pulsa la vista previa para ampliarla.|Sélectionnez un fichier à gauche et cliquez pour agrandir l’aperçu.|Links eine Datei wählen. Vorschau zum Vergrößern anklicken.|Escolha um arquivo à esquerda. Clique para ampliar a prévia.|Выберите файл слева. Нажмите для увеличения.|左側でファイルを選び、クリックして拡大します。|왼쪽에서 파일을 선택하고 클릭하여 확대하세요.
已选择 {count} 项|Selected: {count}|Selección: {count}|Sélection : {count}|Ausgewählt: {count}|Selecionados: {count}|Выбрано: {count}|選択済み：{count} 件|선택: {count}개
{count} 个子项|Contents: {count}|Contenido: {count}|Contenu : {count}|Inhalt: {count}|Conteúdo: {count}|Внутри: {count}|{count} 項目|하위 항목: {count}개
选择 {name}|Select {name}|Seleccionar {name}|Sélectionner {name}|{name} auswählen|Selecionar {name}|Выбрать {name}|{name} を選択|{name} 선택
复制 {name} 路径|Copy path to {name}|Copiar ruta de {name}|Copier le chemin de {name}|Pfad zu {name} kopieren|Copiar caminho de {name}|Копировать путь к {name}|{name} のパスをコピー|{name} 경로 복사
文件操作已完成|File operation complete|Operación completada|Opération terminée|Dateivorgang abgeschlossen|Operação concluída|Операция завершена|ファイル操作が完了しました|파일 작업 완료
文件操作失败|File operation failed|Error de archivo|Échec de l’opération|Dateivorgang fehlgeschlagen|Falha na operação|Ошибка обработки файла|ファイル操作に失敗しました|파일 작업 실패
每个文件不能超过 80 MiB。|Each file must be at most 80 MiB.|Máximo de 80 MiB por archivo.|80 Mio maximum par fichier.|Höchstens 80 MiB pro Datei.|Máximo de 80 MiB por arquivo.|Не более 80 МиБ на файл.|1 ファイル 80 MiB までです。|파일당 최대 80 MiB입니다.
已复制相对路径|Relative path copied|Ruta relativa copiada|Chemin relatif copié|Relativer Pfad kopiert|Caminho relativo copiado|Относительный путь скопирован|相対パスをコピーしました|상대 경로 복사됨
关闭历史对话|Close history|Cerrar historial|Fermer l’historique|Verlauf schließen|Fechar histórico|Закрыть историю|履歴を閉じる|기록 닫기
搜索历史对话名称…|Search chat titles…|Buscar por título…|Rechercher un titre…|Chattitel suchen…|Pesquisar títulos…|Поиск по названиям…|会話名を検索…|대화 제목 검색…
搜索历史对话名称|Search chat titles|Buscar por título|Rechercher un titre|Chattitel suchen|Pesquisar títulos|Поиск по названиям|会話名を検索|대화 제목 검색
清空历史搜索|Clear history search|Borrar búsqueda|Effacer la recherche|Suche leeren|Limpar pesquisa|Сбросить поиск|履歴検索をクリア|기록 검색 지우기
历史归档日期筛选|Archive date filter|Filtro por fecha|Filtre par date|Datumsfilter|Filtro de data|Фильтр по дате|アーカイブ日フィルター|보관 날짜 필터
按日期筛选历史归档|Filter history by date|Filtrar historial por fecha|Filtrer l’historique par date|Verlauf nach Datum filtern|Filtrar por data|Фильтр истории по дате|日付で履歴を絞り込む|날짜별 기록 필터
选择归档日期|Choose archive date|Elegir fecha|Choisir la date|Datum wählen|Escolher data|Выбрать дату|日付を選択|날짜 선택
正在查看该自然日的历史对话|Showing chats for this date|Chats de esta fecha|Conversations de ce jour|Chats dieses Tages|Conversas deste dia|Чаты за этот день|この日の会話|해당 날짜의 대화
按上海自然日筛选历史归档|Dates use Shanghai time|Fechas en hora de Shanghái|Dates à l’heure de Shanghai|Datum in Shanghai-Zeit|Datas no horário de Xangai|Даты по времени Шанхая|上海時間で表示|상하이 시간 기준
当前对话会在后台继续运行，可以切换到其他对话。|This chat will keep running in the background. You can switch chats.|El chat seguirá en segundo plano. Puedes cambiar de chat.|Cette conversation continue en arrière-plan. Vous pouvez changer de conversation.|Dieser Chat läuft im Hintergrund weiter. Wechseln ist möglich.|Esta conversa continua em segundo plano. Você pode trocar de conversa.|Чат продолжится в фоне. Можно переключиться.|会話はバックグラウンドで続きます。切り替え可能です。|대화가 백그라운드에서 계속됩니다. 다른 대화로 전환할 수 있습니다.
正在保存当前对话并切换…|Saving and switching chats…|Guardando y cambiando de chat…|Enregistrement et changement de conversation…|Chat wird gespeichert und gewechselt…|Salvando e trocando de conversa…|Сохранение и переключение…|保存して会話を切り替えています…|저장 후 대화 전환 중…
正在加载历史对话|Loading history|Cargando historial|Chargement de l’historique|Verlauf wird geladen|Carregando histórico|Загрузка истории|履歴を読み込んでいます|기록 불러오는 중
历史对话加载失败|Could not load history|No se pudo cargar el historial|Échec du chargement de l’historique|Verlauf konnte nicht geladen werden|Falha ao carregar histórico|Не удалось загрузить историю|履歴を読み込めませんでした|기록을 불러오지 못했습니다
选择历史归档日期|Choose a date in history|Seleccionar fecha del historial|Choisir une date de l’historique|Verlaufsdatum wählen|Escolher data do histórico|Выбрать дату истории|履歴の日付を選択|기록 날짜 선택
周|Week|Sem.|Sem.|Woche|Sem.|Нед.|週|주
月|Month|Mes|Mois|Monat|Mês|Мес.|月|월
上一周|Previous week|Semana anterior|Semaine précédente|Vorherige Woche|Semana anterior|Предыдущая неделя|前週|이전 주
下一周|Next week|Semana siguiente|Semaine suivante|Nächste Woche|Próxima semana|Следующая неделя|翌週|다음 주
上一个月|Previous month|Mes anterior|Mois précédent|Vorheriger Monat|Mês anterior|Предыдущий месяц|前月|이전 달
下一个月|Next month|Mes siguiente|Mois suivant|Nächster Monat|Próximo mês|Следующий месяц|翌月|다음 달
今天|Today|Hoy|Aujourd’hui|Heute|Hoje|Сегодня|今日|오늘
确认切换|Confirm switch|Confirmar cambio|Confirmer le changement|Wechsel bestätigen|Confirmar troca|Подтвердить переход|切り替えを確認|전환 확인
确认全部删除|Delete all|Eliminar todo|Tout supprimer|Alle löschen|Excluir tudo|Удалить всё|すべて削除|모두 삭제
等待批准|Awaiting approval|Pendiente de aprobación|En attente d’approbation|Wartet auf Freigabe|Aguardando aprovação|Ожидает одобрения|承認待ち|승인 대기
已拒绝|Rejected|Rechazado|Refusé|Abgelehnt|Recusado|Отклонено|却下済み|거부됨
等待执行|Queued|En cola|En attente|In Warteschlange|Na fila|В очереди|実行待ち|실행 대기
正在执行|Running|En ejecución|En cours|Wird ausgeführt|Executando|Выполняется|実行中|실행 중
展开任务计划|Expand plan|Ampliar plan|Développer le plan|Plan ausklappen|Expandir plano|Развернуть план|計画を展開|계획 펼치기
折叠任务计划|Collapse plan|Contraer plan|Réduire le plan|Plan einklappen|Recolher plano|Свернуть план|計画を折りたたむ|계획 접기
任务计划已完成|Plan complete|Plan completado|Plan terminé|Plan abgeschlossen|Plano concluído|План выполнен|計画完了|계획 완료
任务计划等待用户批准|Plan awaiting your approval|Plan pendiente de tu aprobación|Plan à approuver|Plan wartet auf deine Freigabe|Plano aguardando sua aprovação|План ждёт вашего одобрения|計画の承認待ちです|계획 승인 대기 중
执行进度|Progress|Progreso|Progression|Fortschritt|Progresso|Ход выполнения|進捗|진행 상황
任务计划步骤|Plan steps|Pasos del plan|Étapes du plan|Planschritte|Etapas do plano|Шаги плана|計画のステップ|계획 단계
暂停任务|Pause task|Pausar tarea|Suspendre la tâche|Aufgabe pausieren|Pausar tarefa|Приостановить задачу|タスクを一時停止|작업 일시 중지
拒绝|Reject|Rechazar|Refuser|Ablehnen|Recusar|Отклонить|却下|거절
修改|Edit|Editar|Modifier|Bearbeiten|Editar|Изменить|編集|수정
批准执行|Approve and run|Aprobar y ejecutar|Approuver et lancer|Freigeben und starten|Aprovar e executar|Одобрить и запустить|承認して実行|승인 및 실행
修改计划|Edit plan|Editar plan|Modifier le plan|Plan bearbeiten|Editar plano|Изменить план|計画を編集|계획 수정
重试步骤|Retry step|Reintentar paso|Réessayer l’étape|Schritt wiederholen|Repetir etapa|Повторить шаг|ステップを再試行|단계 재시도
继续执行|Resume|Continuar|Reprendre|Fortsetzen|Retomar|Продолжить|再開|계속 실행
暂停任务？|Pause task?|¿Pausar la tarea?|Suspendre la tâche ?|Aufgabe pausieren?|Pausar tarefa?|Приостановить задачу?|タスクを一時停止しますか？|작업을 일시 중지할까요?
任务将在当前步骤结束后暂停，剩余步骤会保留，可稍后继续执行。|The task will pause after this step. You can resume the remaining steps later.|La tarea se pausará tras este paso. Podrás continuar más tarde.|La tâche sera suspendue après cette étape. Vous pourrez la reprendre plus tard.|Nach diesem Schritt wird pausiert. Die übrigen Schritte können später fortgesetzt werden.|A tarefa será pausada após esta etapa. Retome as etapas restantes depois.|Задача остановится после этого шага. Остальные шаги можно выполнить позже.|このステップの後に一時停止し、残りは後で再開できます。|이 단계 후 일시 중지합니다. 남은 단계는 나중에 이어서 실행할 수 있습니다.
任务计划：{title}|Plan: {title}|Plan: {title}|Plan : {title}|Plan: {title}|Plano: {title}|План: {title}|計画：{title}|계획: {title}
{count} 步|Steps: {count}|Pasos: {count}|Étapes : {count}|Schritte: {count}|Etapas: {count}|Шагов: {count}|{count} ステップ|{count}단계
批准后自动开始执行。|Runs automatically after approval.|Se ejecutará al aprobarse.|Démarre après approbation.|Startet automatisch nach Freigabe.|Inicia após aprovação.|Запустится после одобрения.|承認後に自動実行します。|승인 후 자동 실행됩니다.
请批准计划后开始执行。|Approve the plan to start.|Aprueba el plan para comenzar.|Approuvez le plan pour démarrer.|Zum Start den Plan freigeben.|Aprove o plano para iniciar.|Одобрите план для запуска.|実行するには計画を承認してください。|시작하려면 계획을 승인하세요.
任务计划中的全部步骤均已执行完成。|All plan steps are complete.|Se completaron todos los pasos.|Toutes les étapes sont terminées.|Alle Schritte sind abgeschlossen.|Todas as etapas foram concluídas.|Все шаги выполнены.|すべてのステップが完了しました。|모든 단계가 완료되었습니다.
该任务计划已停止，不会继续执行。|This plan has stopped and will not resume.|El plan se detuvo y no se reanudará.|Ce plan est arrêté et ne reprendra pas.|Dieser Plan wurde beendet.|O plano foi encerrado e não será retomado.|План остановлен и не возобновится.|計画は停止され、再開されません。|계획이 중단되어 재개되지 않습니다.
任务计划已批准，等待运行时执行。|Plan approved and queued.|Plan aprobado y en cola.|Plan approuvé, en attente.|Plan freigegeben und eingereiht.|Plano aprovado e na fila.|План одобрен и в очереди.|承認済み、実行待ちです。|계획 승인 완료, 실행 대기 중입니다.
任务执行失败，请检查任务日志。|Task failed. Check the log.|Tarea fallida. Revisa el registro.|Échec de la tâche. Consultez le journal.|Aufgabe fehlgeschlagen. Protokoll prüfen.|A tarefa falhou. Consulte o registro.|Ошибка задачи. Проверьте журнал.|失敗しました。ログを確認してください。|작업 실패. 로그를 확인하세요.
模型与上下文|Model and context|Modelo y contexto|Modèle et contexte|Modell und Kontext|Modelo e contexto|Модель и контекст|モデルとコンテキスト|모델 및 컨텍스트
关闭模型与上下文|Close model and context|Cerrar modelo y contexto|Fermer le panneau du modèle|Modell und Kontext schließen|Fechar modelo e contexto|Закрыть панель модели|モデルとコンテキストを閉じる|모델 및 컨텍스트 닫기
当前模型|Current model|Modelo actual|Modèle actuel|Aktuelles Modell|Modelo atual|Текущая модель|現在のモデル|현재 모델
思考强度|Reasoning effort|Esfuerzo de razonamiento|Effort de raisonnement|Denkaufwand|Esforço de raciocínio|Глубина рассуждения|推論の強度|추론 강도
顶部模型思考强度|Model reasoning effort|Razonamiento del modelo|Raisonnement du modèle|Denkaufwand des Modells|Raciocínio do modelo|Глубина рассуждения модели|モデルの推論強度|모델 추론 강도
当前上下文参数|Current context settings|Contexto actual|Contexte actuel|Aktueller Kontext|Contexto atual|Текущий контекст|現在のコンテキスト設定|현재 컨텍스트 설정
上下文运行参数|Runtime context settings|Parámetros de contexto|Paramètres du contexte|Kontextparameter|Parâmetros de contexto|Параметры контекста|コンテキスト実行設定|컨텍스트 실행 설정
Token · 本地估算|Tokens · local estimate|Tokens · estimación local|Jetons · estimation locale|Token · lokal geschätzt|Tokens · estimativa local|Токены · локальная оценка|トークン · ローカル推定|토큰 · 로컬 추정
自动压缩阈值|Auto-compaction threshold|Umbral de compresión|Seuil de compression auto|Automatische Kompressionsschwelle|Limite de compressão automática|Порог автосжатия|自動圧縮のしきい値|자동 압축 임계값
历史压缩目标|History target|Objetivo del historial|Cible de l’historique|Verlaufsziel|Meta do histórico|Цель сжатия истории|履歴圧縮の目標|기록 압축 목표
当前输入占用|Current input usage|Entrada utilizada|Entrée utilisée|Eingabeverbrauch|Entrada utilizada|Использовано для ввода|現在の入力使用量|현재 입력 사용량
最低输出预留|Minimum output reserve|Reserva mínima de salida|Réserve de sortie minimale|Minimale Ausgabereserve|Reserva mínima de saída|Минимальный резерв вывода|最小出力予約量|최소 출력 예비량
可用输出上限|Available output limit|Límite de salida disponible|Limite de sortie disponible|Verfügbares Ausgabelimit|Limite de saída disponível|Доступный лимит вывода|利用可能な出力上限|가용 출력 한도
Web 后端连接异常，请检查服务。|Cannot reach the web service. Check the server.|No hay conexión. Comprueba el servidor.|Service web inaccessible. Vérifiez le serveur.|Webdienst nicht erreichbar. Server prüfen.|Serviço indisponível. Verifique o servidor.|Нет связи с веб-сервисом. Проверьте сервер.|Web サービスに接続できません。サーバーを確認してください。|웹 서비스에 연결할 수 없습니다. 서버를 확인하세요.
正在为此用户创建独立对话…|Creating a separate chat…|Creando otro chat…|Création d’une nouvelle conversation…|Separater Chat wird erstellt…|Criando outra conversa…|Создаём отдельный чат…|新しい会話を作成中…|새 대화 만드는 중…
正在恢复最近的对话…|Restoring the last chat…|Restaurando el último chat…|Restauration de la dernière conversation…|Letzter Chat wird wiederhergestellt…|Restaurando a última conversa…|Восстановление последнего чата…|前回の会話を復元中…|최근 대화 복원 중…
创建独立对话失败，请重试。|Could not create a chat. Try again.|No se pudo crear el chat. Reinténtalo.|Création impossible. Réessayez.|Chat konnte nicht erstellt werden. Erneut versuchen.|Falha ao criar conversa. Tente de novo.|Не удалось создать чат. Повторите попытку.|会話を作成できませんでした。再試行してください。|대화를 만들지 못했습니다. 다시 시도하세요.
恢复对话失败，请重试。|Could not restore the chat. Try again.|No se pudo restaurar el chat. Reinténtalo.|Restauration impossible. Réessayez.|Chat konnte nicht wiederhergestellt werden. Erneut versuchen.|Falha ao restaurar conversa. Tente de novo.|Не удалось восстановить чат. Повторите попытку.|会話を復元できませんでした。再試行してください。|대화를 복원하지 못했습니다. 다시 시도하세요.
重试创建对话|Retry creating chat|Volver a crear el chat|Réessayer la création|Erstellung wiederholen|Tentar criar novamente|Повторить создание|作成を再試行|대화 생성 재시도
重试恢复对话|Retry restoring chat|Volver a restaurar|Réessayer la restauration|Wiederherstellung wiederholen|Tentar restaurar novamente|Повторить восстановление|復元を再試行|대화 복원 재시도
知识库开关|Knowledge sources|Fuentes de conocimiento|Sources de connaissances|Wissensquellen|Fontes de conhecimento|Источники знаний|知識ソース|지식 소스
工具执行|Tool execution|Ejecución de herramientas|Exécution des outils|Werkzeugausführung|Execução de ferramentas|Выполнение инструментов|ツール実行|도구 실행
调度与超时|Scheduling and timeouts|Programación y tiempos de espera|Planification et délais|Zeitplanung und Zeitlimits|Agendamento e prazos|Расписание и тайм-ауты|スケジュールとタイムアウト|일정 및 시간 제한
Provider 并发控制|Provider concurrency|Concurrencia del proveedor|Simultanéité du fournisseur|Anbieterparallelität|Simultaneidade do provedor|Параллелизм провайдера|プロバイダーの同時実行|공급자 동시 실행
Web 与消息并发|Web and message concurrency|Concurrencia web y de mensajes|Simultanéité web et messages|Web- und Nachrichtenparallelität|Simultaneidade da web e mensagens|Параллелизм веба и сообщений|Web とメッセージの同時実行|웹 및 메시지 동시 실행
子代理队列与 Cron 退避|Subagent queue and Cron backoff|Cola de subagentes y espera de Cron|File des sous-agents et temporisation Cron|Unteragentenwarteschlange und Cron-Wartezeit|Fila de subagentes e espera do Cron|Очередь субагентов и отсрочка Cron|サブエージェントのキューと Cron の待機|하위 에이전트 대기열 및 Cron 지연
云端版本检查|Check for updates|Buscar actualizaciones|Rechercher des mises à jour|Nach Updates suchen|Verificar atualizações|Проверка обновлений|更新の確認|업데이트 확인
云端|Remote|Remoto|Distant|Remote|Remoto|На сервере|リモート|원격
无需执行更新。|No update needed.|No se necesita actualizar.|Aucune mise à jour nécessaire.|Kein Update erforderlich.|Nenhuma atualização necessária.|Обновление не требуется.|更新は不要です。|업데이트가 필요하지 않습니다.
全局配置窗口|Configured window|Ventana configurada|Fenêtre configurée|Konfiguriertes Fenster|Janela configurada|Настроенное окно|設定ウィンドウ|설정된 창
输入容量的 {value}%|{value}% of input capacity|{value}% de la capacidad de entrada|{value} % de la capacité d’entrée|{value} % der Eingabekapazität|{value}% da capacidade de entrada|{value}% от лимита ввода|入力容量の {value}%|입력 용량의 {value}%
历史保留比例 {value}%|History retained: {value}%|Historial conservado: {value}%|Historique conservé : {value} %|Verlauf behalten: {value} %|Histórico mantido: {value}%|Сохранено истории: {value}%|履歴保持率 {value}%|기록 유지 비율 {value}%
已知生成上限按完整输入占用和模型总窗口动态收紧；未声明输出上限时交由上游决定。|The output cap accounts for all input and the model window. If no cap is declared, the provider decides.|El límite se ajusta a la entrada y la ventana. Sin límite declarado, decide el proveedor.|Le plafond dépend de l’entrée et de la fenêtre. Sinon, le fournisseur décide.|Das Limit berücksichtigt Eingabe und Modellfenster. Ohne Angabe entscheidet der Anbieter.|O limite considera a entrada e a janela. Sem limite declarado, o provedor decide.|Лимит учитывает ввод и окно модели. Если он не задан, решает провайдер.|入力全体とモデルの容量に応じて上限を調整します。未指定の場合はプロバイダーが決定します。|입력과 모델 창에 맞춰 한도를 조정합니다. 미지정 시 공급자가 결정합니다.
模型输入上限 · Token|Model input limit · tokens|Límite de entrada · tokens|Limite d’entrée · jetons|Eingabelimit · Token|Limite de entrada · tokens|Лимит ввода · токены|モデル入力上限 · トークン|모델 입력 한도 · 토큰
模型窗口 · Token|Model window · tokens|Ventana del modelo · tokens|Fenêtre du modèle · jetons|Modellfenster · Token|Janela do modelo · tokens|Окно модели · токены|モデルのウィンドウ · トークン|모델 창 · 토큰
配置兜底 · Token|Configured fallback · tokens|Valor de reserva · tokens|Valeur de repli · jetons|Ersatzwert · Token|Valor padrão · tokens|Резервное значение · токены|設定の既定値 · トークン|설정 기본값 · 토큰
确认切换历史对话？|Switch to this chat?|¿Cambiar a este chat?|Ouvrir cette conversation ?|Zu diesem Chat wechseln?|Mudar para esta conversa?|Перейти к этому чату?|この会話に切り替えますか？|이 대화로 전환할까요?
确认删除全部历史对话？|Delete all chat history?|¿Eliminar todo el historial?|Supprimer tout l’historique ?|Gesamten Verlauf löschen?|Excluir todo o histórico?|Удалить всю историю?|履歴をすべて削除しますか？|모든 대화 기록을 삭제할까요?
任务计划已暂停。修改计划后可继续执行剩余步骤。|Plan paused. Edit it to continue with the remaining steps.|Plan en pausa. Edítalo para continuar.|Plan suspendu. Modifiez-le pour poursuivre.|Plan pausiert. Zum Fortsetzen bearbeiten.|Plano pausado. Edite para continuar.|План приостановлен. Измените его для продолжения.|計画は一時停止中です。編集後に再開できます。|계획 일시 중지. 수정 후 남은 단계를 계속할 수 있습니다.
任务计划已暂停。重试失败步骤后将按 auto_accept 自动恢复执行。|Plan paused. Retrying the failed step will resume it automatically.|Plan pausado. Reintenta el paso fallido para reanudarlo.|Plan suspendu. Réessayez l’étape pour reprendre automatiquement.|Plan pausiert. Erneuter Versuch setzt ihn automatisch fort.|Plano pausado. Repita a etapa para retomar automaticamente.|Повторите неудачный шаг для автоматического продолжения.|失敗したステップを再試行すると自動再開します。|실패한 단계를 재시도하면 자동 재개됩니다.
任务计划已暂停。重试会先重置失败步骤；是否自动继续由“修正后自动激活”配置决定。|Plan paused. Retry resets the failed step. Auto-resume depends on the reactivation setting.|Plan pausado. El reintento restablece el paso y la reanudación depende de la configuración.|Plan suspendu. La reprise après réinitialisation dépend du réglage de réactivation.|Plan pausiert. Nach dem Zurücksetzen entscheidet die Einstellung über die Fortsetzung.|Plano pausado. A retomada após redefinir a etapa depende da configuração.|План приостановлен. После сброса шага продолжение зависит от настройки.|再試行で失敗ステップをリセットします。自動再開は設定によります。|재시도로 실패 단계를 초기화합니다. 자동 재개는 설정에 따릅니다.
`

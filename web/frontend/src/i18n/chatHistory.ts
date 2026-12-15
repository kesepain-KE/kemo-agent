export const chatHistoryMessages = `
Web 可切换，定时任务与其他渠道只读查看|Switch between Web chats. Other channels and scheduled tasks are read-only.|Puedes cambiar de chat web. Otros canales y tareas son de solo lectura.|Basculez entre discussions Web. Autres canaux et tâches en lecture seule.|Web-Chats sind wechselbar. Andere Kanäle und Termine sind schreibgeschützt.|Alterne entre conversas Web. Outros canais e tarefas são somente leitura.|Переключаться можно только между веб-чатами. Остальные доступны для чтения.|Web 会話は切り替え可能。定期タスクと他のチャネルは読み取り専用です。|웹 대화만 전환할 수 있으며 예약 작업과 다른 채널은 읽기 전용입니다.
{count} 条 Web|Web: {count}|Web: {count}|Web : {count}|Web: {count}|Web: {count}|Веб: {count}|Web {count} 件|웹 {count}건
{count} 条 APP|App: {count}|App: {count}|Appli : {count}|App: {count}|App: {count}|Приложение: {count}|アプリ {count} 件|앱 {count}건
摘要生成失败 · 已停止自动重试|Summary failed · Retries stopped|Falló el resumen · Sin más reintentos|Échec du résumé · Essais arrêtés|Zusammenfassung fehlgeschlagen · Keine weiteren Versuche|Falha no resumo · Tentativas encerradas|Ошибка сводки · Повторы остановлены|要約に失敗 · 自動再試行停止|요약 실패 · 자동 재시도 중지
摘要生成失败 · 第 {attempt}/{max} 次|Summary failed · Attempt {attempt}/{max}|Fallo del resumen · Intento {attempt}/{max}|Échec du résumé · Essai {attempt}/{max}|Zusammenfassung fehlgeschlagen · Versuch {attempt}/{max}|Falha no resumo · Tentativa {attempt}/{max}|Ошибка сводки · Попытка {attempt}/{max}|要約に失敗 · {attempt}/{max} 回目|요약 실패 · {attempt}/{max}회
{time} 自动重试|Retry at {time}|Reintento a las {time}|Nouvel essai à {time}|Neuer Versuch um {time}|Nova tentativa às {time}|Повтор в {time}|{time} に再試行|{time}에 재시도
等待自动重试|Waiting to retry|Esperando reintento|En attente du prochain essai|Warten auf Wiederholung|Aguardando nova tentativa|Ожидание повтора|自動再試行待ち|자동 재시도 대기
{rounds} 次整合 · {cards} 张卡片|Integrations: {rounds} · Cards: {cards}|Integraciones: {rounds} · Tarjetas: {cards}|Intégrations : {rounds} · Cartes : {cards}|Integrationen: {rounds} · Karten: {cards}|Integrações: {rounds} · Cartões: {cards}|Объединений: {rounds} · Карточек: {cards}|統合 {rounds} 回 · カード {cards} 枚|통합 {rounds}회 · 카드 {cards}개
立即重新生成摘要|Regenerate summary now|Regenerar resumen|Régénérer le résumé|Jetzt neu zusammenfassen|Gerar resumo novamente|Пересоздать сводку|今すぐ要約を再生成|지금 요약 다시 생성
删除对话 {name}|Delete chat {name}|Eliminar chat {name}|Supprimer la discussion {name}|Chat {name} löschen|Excluir conversa {name}|Удалить чат {name}|会話 {name} を削除|대화 {name} 삭제
请尝试输入其他对话名称或渠道。|Try another chat name or channel.|Prueba otro nombre o canal.|Essayez un autre nom ou canal.|Anderen Chatnamen oder Kanal versuchen.|Tente outro nome ou canal.|Попробуйте другое имя чата или канал.|他の会話名やチャネルをお試しください。|다른 대화 이름이나 채널을 입력하세요.
切换前会保存当前对话。智能体运行期间切换可能造成状态异常，请确认当前运行已经结束。|The current chat will be saved. Wait for the agent to finish before switching to avoid inconsistent state.|Se guardará el chat actual. Espera a que termine el agente antes de cambiar para evitar errores.|La discussion sera enregistrée. Attendez la fin de l’exécution avant de changer pour éviter les incohérences.|Der Chat wird gespeichert. Vor dem Wechsel den Lauf beenden lassen, um Fehler zu vermeiden.|A conversa será salva. Aguarde o agente terminar antes de alternar para evitar inconsistências.|Чат будет сохранён. Чтобы избежать ошибок, дождитесь завершения работы агента.|現在の会話を保存します。状態の不整合を避けるため、実行終了後に切り替えてください。|현재 대화를 저장합니다. 상태 오류를 방지하려면 에이전트 실행이 끝난 후 전환하세요.
用户消息历史|User message history|Historial de mensajes del usuario|Historique des messages utilisateur|Benutzernachrichten|Histórico de mensagens do usuário|История сообщений пользователя|ユーザーメッセージ履歴|사용자 메시지 기록
当前轮次位置|Current turn|Turno actual|Tour actuel|Aktueller Durchgang|Turno atual|Текущий ход|現在のターン|현재 차례
正在定位消息…|Locating message…|Buscando mensaje…|Recherche du message…|Nachricht wird gesucht…|Localizando mensagem…|Поиск сообщения…|メッセージを検索中…|메시지 찾는 중…
搜索本对话的用户消息|Search your messages in this chat|Buscar tus mensajes en este chat|Rechercher vos messages ici|Eigene Nachrichten im Chat suchen|Buscar suas mensagens na conversa|Поиск своих сообщений в чате|この会話の自分のメッセージを検索|이 대화의 내 메시지 검색
匹配 {count} 条|Matches: {count}|Resultados: {count}|Résultats : {count}|Treffer: {count}|Resultados: {count}|Совпадений: {count}|{count} 件一致|일치 {count}건
{count} 轮对话|Turns: {count}|Turnos: {count}|Tours : {count}|Durchgänge: {count}|Turnos: {count}|Ходов: {count}|{count} ターン|대화 {count}회
仅本对话的用户消息|Only your messages in this chat|Solo tus mensajes de este chat|Vos messages dans cette discussion|Nur eigene Nachrichten in diesem Chat|Só suas mensagens nesta conversa|Только ваши сообщения в этом чате|この会話の自分のメッセージのみ|이 대화의 내 메시지만
没有匹配的用户消息|No matching messages|Sin mensajes coincidentes|Aucun message correspondant|Keine passenden Nachrichten|Nenhuma mensagem encontrada|Сообщения не найдены|一致するメッセージなし|일치하는 메시지 없음
第 {round} 轮|Turn {round}|Turno {round}|Tour {round}|Durchgang {round}|Turno {round}|Ход {round}|第 {round} ターン|{round}회차
继续显示（还有 {count} 条）|Show more ({count} left)|Mostrar más (quedan {count})|Afficher plus ({count} restants)|Mehr anzeigen (noch {count})|Mostrar mais (restam {count})|Показать ещё (осталось: {count})|さらに表示（残り {count} 件）|더 보기({count}개 남음)
正在定位消息。|Locating message.|Buscando mensaje.|Recherche du message.|Nachricht wird gesucht.|Localizando mensagem.|Поиск сообщения.|メッセージを検索中。|메시지를 찾고 있습니다.
当前第 {round} 轮，共 {total} 轮|Turn {round} of {total}|Turno {round} de {total}|Tour {round} sur {total}|Durchgang {round} von {total}|Turno {round} de {total}|Ход {round} из {total}|全 {total} ターン中 {round} ターン目|전체 {total}회 중 {round}회차
未答复时将于 {time} 后自动进入执行队列。|Without a reply, execution will be queued after {time}.|Sin respuesta, se pondrá en cola después de {time}.|Sans réponse, mise en file après {time}.|Ohne Antwort erfolgt die Einreihung nach {time}.|Sem resposta, entra na fila após {time}.|Без ответа задача попадёт в очередь после {time}.|未回答の場合は {time} 以降に自動でキューに入ります。|응답이 없으면 {time} 이후 자동으로 대기열에 추가됩니다.
正在思考|Thinking|Pensando|Réflexion|Denke nach|Pensando|Размышление|思考中|생각 중
思考过程|Reasoning|Razonamiento|Raisonnement|Gedankengang|Raciocínio|Рассуждение|思考過程|사고 과정
等待内容…|Waiting for content…|Esperando contenido…|En attente…|Warte auf Inhalt…|Aguardando conteúdo…|Ожидание данных…|内容を待機中…|내용 대기 중…
复制思考过程|Copy reasoning|Copiar razonamiento|Copier le raisonnement|Gedankengang kopieren|Copiar raciocínio|Копировать рассуждение|思考過程をコピー|사고 과정 복사
未知工具|Unknown tool|Herramienta desconocida|Outil inconnu|Unbekanntes Werkzeug|Ferramenta desconhecida|Неизвестный инструмент|不明なツール|알 수 없는 도구
超时后未确认退出，执行结果尚未确认，请先核对状态，勿重复执行。|Exit was not confirmed after timeout. Check the result before trying again.|No se confirmó la salida tras agotar el tiempo. Comprueba el estado antes de repetir.|Arrêt non confirmé après expiration. Vérifiez l’état avant de relancer.|Beendigung nach Timeout unbestätigt. Vor erneutem Ausführen Status prüfen.|Saída não confirmada após o limite. Verifique o estado antes de repetir.|Выход по тайм-ауту не подтверждён. Проверьте состояние до повтора.|タイムアウト後の終了を確認できません。再実行前に状態を確認してください。|시간 초과 후 종료가 확인되지 않았습니다. 다시 실행하기 전에 상태를 확인하세요.
输入参数|Input arguments|Parámetros de entrada|Paramètres d’entrée|Eingabeparameter|Parâmetros de entrada|Входные параметры|入力パラメーター|입력 매개변수
结果快照（不完整）|Result snapshot (incomplete)|Resultado parcial|Aperçu du résultat (incomplet)|Ergebnis (unvollständig)|Resultado parcial|Снимок результата (неполный)|結果のスナップショット（不完全）|결과 스냅샷(불완전)
工具仍在运行，完成后显示结果|Tool still running. Results will appear when it finishes.|Herramienta en curso. El resultado aparecerá al terminar.|Outil en cours. Le résultat apparaîtra à la fin.|Werkzeug läuft noch. Ergebnis folgt nach Abschluss.|Ferramenta em execução. O resultado aparecerá ao concluir.|Инструмент работает. Результат появится по завершении.|ツールの終了後に結果が表示されます。|도구 실행이 끝나면 결과가 표시됩니다.
任务计划运行统计|Plan execution metrics|Estadísticas del plan|Statistiques du plan|Planausführung|Estatísticas do plano|Статистика плана|計画の実行統計|계획 실행 통계
运行统计|Run metrics|Estadísticas|Statistiques|Laufstatistik|Estatísticas|Статистика запуска|実行統計|실행 통계
输入|Input|Entrada|Entrée|Eingabe|Entrada|Ввод|入力|입력
输出|Output|Salida|Sortie|Ausgabe|Saída|Вывод|出力|출력
缓存|Cache|Caché|Cache|Cache|Cache|Кэш|キャッシュ|캐시
命中率|Hit rate|Tasa de aciertos|Taux de succès|Trefferquote|Taxa de acertos|Доля попаданий|ヒット率|적중률
本轮所有模型请求的累计计量|Totals for all model requests in this turn|Totales de solicitudes de este turno|Total des requêtes de ce tour|Summe aller Modellanfragen dieser Runde|Totais de solicitações deste turno|Сумма запросов модели за ход|このターンの全モデルリクエストの合計|이번 차례의 전체 모델 요청 합계
请求|Requests|Solicitudes|Requêtes|Anfragen|Solicitações|Запросы|リクエスト|요청
搜索{kind}|Search {kind}|Buscar {kind}|Rechercher : {kind}|{kind} suchen|Buscar {kind}|Поиск: {kind}|{kind}を検索|{kind} 검색
清空{kind}搜索|Clear search: {kind}|Borrar búsqueda: {kind}|Effacer la recherche : {kind}|Suche leeren: {kind}|Limpar busca: {kind}|Очистить поиск: {kind}|{kind}の検索をクリア|{kind} 검색 지우기
{kind}层级|Scope: {kind}|Ámbito: {kind}|Portée : {kind}|Bereich: {kind}|Escopo: {kind}|Уровень: {kind}|{kind}の範囲|{kind} 범위
{year}年{month}月|{year}-{month}|{month}/{year}|{month}/{year}|{month}/{year}|{month}/{year}|{month}.{year}|{year}年{month}月|{year}년 {month}월
{year}年{month}月{day}日|{year}-{month}-{day}|{day}/{month}/{year}|{day}/{month}/{year}|{day}.{month}.{year}|{day}/{month}/{year}|{day}.{month}.{year}|{year}年{month}月{day}日|{year}년 {month}월 {day}일
`

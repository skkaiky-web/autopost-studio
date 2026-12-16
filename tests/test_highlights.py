import sys
import unittest
import threading
from unittest.mock import Mock
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from highlights import accepted, proposals, limit_for_video, focus_event, confirm_gameplay, clean_response


class HighlightTests(unittest.TestCase):
    def test_second_review_rejects_unconfirmed_action_and_does_not_publish_speculative_kill(self):
        clip={'start':0,'end':30,'title':'Destruição e vitória','highlight_evidence':{'event_at':5,'event':'Vitória'}}
        cache=Mock();cache.get.return_value={'confirmed':False,'confidence':0,'category':'nenhum','visible_change':'Só deslocamento.'}
        result,_=confirm_gameplay(Path('unused'),clip,{'ollama_model':'local'},cache,threading.Event(),lambda _:None)
        self.assertIsNone(result)
        cache.get.return_value={'confirmed':True,'confidence':4,'category':'combate','visible_change':'Disparo visível no segundo quadro.'}
        result,_=confirm_gameplay(Path('unused'),clip,{'ollama_model':'local'},cache,threading.Event(),lambda _:None)
        self.assertEqual(result['title'],'Combate durante a partida')
        self.assertNotIn('tiros',result['caption'])
        self.assertNotIn('vitória',result['caption'])

    def test_local_response_encoding_repair_preserves_valid_unicode(self):
        self.assertEqual(clean_response({'text':'ação'.encode('utf-8').decode('latin-1')})['text'],'ação')
        self.assertEqual(clean_response({'text':'ação 日本語'})['text'],'ação 日本語')

    def test_event_export_drops_idle_lead_in_and_stays_inside_reviewed_interval(self):
        clip={'start':100,'end':160,'highlight_evidence':{'event_at':135}}
        focused=focus_event(clip,20,60)
        self.assertEqual((focused['start'],focused['end']),(130,160))
        for at in (101,159):
            result=focus_event({**clip,'highlight_evidence':{'event_at':at}},20,60)
            self.assertTrue(100<=result['start']<result['end']<=160)
            self.assertTrue(result['start']<=at<=result['end'])
            self.assertTrue(20<=result['end']-result['start']<=60)

    def answer(self, **changes):
        return dict(is_highlight=True,event_type='combate',event_at=15.,intensity=4,payoff=4,confidence=4,
                    before='Adversário aparece pela porta.',event='O jogador atira no adversário.',after='O adversário cai e o jogador recua.',
                    title='Confronto na porta',caption='O jogador reage ao adversário.',**changes)

    def test_quantity_auto_is_not_old_three_cap(self):
        self.assertEqual(limit_for_video({'quantity_mode':'Automática','count':3},13103),22)
        self.assertEqual(limit_for_video({'quantity_mode':'Limite manual','count':12},13103),12)
        self.assertEqual(limit_for_video({'quantity_mode':'Automática','count':3},50),1)
        self.assertEqual(limit_for_video({'quantity_mode':'Automática','count':3},100000),30)

    def test_complete_dialogue_is_not_gameplay_action(self):
        answer=self.answer();answer.update(event_type='informacao',intensity=5,payoff=5,confidence=5)
        self.assertIsNone(accepted(answer,{},'Gameplay: ação e reações',[15.]))

    def test_event_needs_evidence_confidence_and_payoff(self):
        good=self.answer()
        self.assertIsNotNone(accepted(good,{'start':0,'end':40},'Gameplay: ação e reações',[15.]))
        for patch in [{'is_highlight':False},{'intensity':1},{'payoff':1},{'confidence':1},{'after':''},{'event_at':90}]:
            self.assertIsNone(accepted({**good,**patch},{'start':0,'end':40},'Gameplay: ação e reações',[15.]))

    def test_proposals_cover_late_action_preserve_bounds_and_do_not_approve_audio(self):
        sounds=[{'start':t,'end':t+5,'predictions':[{'label':'Gunshot, gunfire','score':.9}]} for t in (620,625,1500,2500,3500)]
        pool=proposals(4000,[],{'sounds':sounds},20,60,12,'Gameplay: ação e reações')
        self.assertTrue(any(c['peak']>3400 and c['origin']=='sound_or_reaction' for c in pool))
        self.assertTrue(any(c['origin']=='visual_sample' for c in pool))
        self.assertTrue(all(0<=c['start']<c['end']<=4000 and 20<=c['end']-c['start']<=60 for c in pool))
        self.assertTrue(all('highlight_evidence' not in c for c in pool))

    def test_short_video_and_speech_at_boundary(self):
        segments=[{'start':1,'end':24,'text':'Olha isso!'}]
        pool=proposals(25,segments,{},20,60,1,'Gameplay: ação e reações')
        self.assertTrue(pool)
        self.assertTrue(all(0<=c['start']<c['end']<=25 for c in pool))


if __name__=='__main__': unittest.main()

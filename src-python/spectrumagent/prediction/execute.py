"""Streaming observations -> frozen transform -> estimator -> immutable outputs."""
import csv
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED
from io import BytesIO
import base64
import numpy as np
from PIL import Image
from spectrumagent.csv_store.store import json_bytes, fail
from .inputs import IDENTITIES, image_batches, table_batches


def compute(service,context,binding,loaded,temporary):
    descriptor=loaded.descriptor;source=binding['source'];params=context['intent']['parameters']
    check=lambda:service.check(context)
    images=[];maps={};count=0;preview=[]
    iterator=(image_batches(source,params,descriptor,temporary,check,images) if source['kind']=='envi' else
              table_batches(source,params,descriptor,service.store,check))
    classes=descriptor['classes'];classification=descriptor['task']=='classification'
    class_index={code:i for i,code in enumerate(classes or [])}
    columns=[*IDENTITIES,'row','col','participating_pixels','prediction']+(['score_'+str(i) for i in range(len(classes))] if classification else [])
    try:
        with (temporary/'predictions.csv').open('x',encoding='utf-8-sig',newline='') as stream:
            writer=csv.DictWriter(stream,fieldnames=columns);writer.writeheader()
            for X,identities,level,image in iterator:
                check();prediction,scores=loaded.predict(X,level)
                if image is not None and image not in maps:
                    state=images[image]
                    a=np.memmap(temporary/f'map-{image}.bin',mode='w+',dtype='float64',shape=tuple(state['shape']));a[:]=np.nan
                    maps[image]=a
                for i,(identity,value) in enumerate(zip(identities,prediction)):
                    row={**identity,'prediction':str(value) if classification else float(value)}
                    if scores is not None:row.update({'score_'+str(j):float(v) for j,v in enumerate(scores[i])})
                    writer.writerow(row);count+=1
                    if len(preview)<10:preview.append(row)
                    if image is not None:
                        encoded=class_index[str(value)] if classification else float(value)
                        if identity['row'] is not None:maps[image][identity['row'],identity['col']]=encoded
                        elif identity['region_id'] is not None:
                            state=images[image];j=state['region_index'].index(identity['region_id']);owner=state['owner']
                            from .inputs import tiles
                            for r,c,stop in tiles(tuple(state['shape']),1,16):
                                view=maps[image][r,c:stop];view[owner[r,c:stop]==j]=encoded
        if not count:fail('输入没有可预测的有效观测','PREDICTION_EMPTY')
        visuals=[];image_records=[]
        with ZipFile(temporary/'maps.zip','x',compression=ZIP_DEFLATED) as bundle:
            for image,array in maps.items():
                check();state=images[image]
                output=temporary/f'image-{image}.npz'
                validity=np.memmap(temporary/f'valid-{image}.bin',mode='w+',dtype=np.bool_,shape=array.shape)
                mapped=0
                try:
                    from .inputs import tiles
                    for r,c,stop in tiles(array.shape,1,16):
                        check();validity[r,c:stop]=np.isfinite(array[r,c:stop]);mapped+=int(np.count_nonzero(validity[r,c:stop]))
                    np.savez_compressed(output,values=array,valid=validity)
                finally:validity._mmap.close()
                bundle.write(output,output.name);output.unlink()
                # Display uses an explicit code mapping. Regression never uses argmax.
                stride=max(1,int(np.ceil(max(array.shape)/512)))
                small=np.asarray(array[::stride,::stride]);valid=np.isfinite(small)
                rgb=np.full((*small.shape,3),230,dtype=np.uint8)
                if classification:
                    palette=[[(53+i*83)%210,(91+i*137)%210,(173+i*59)%210] for i in range(len(classes))]
                    for j,color in enumerate(palette):rgb[valid&(small==j)]=color
                    scale=None
                else:
                    low=float(small[valid].min()) if valid.any() else None;high=float(small[valid].max()) if valid.any() else None
                    t=np.zeros(small.shape) if low is None or high==low else (np.where(valid,small,low)-low)/(high-low)
                    rgb[valid]=np.stack([255*t,100+80*(1-abs(2*t-1)),255*(1-t)],axis=-1)[valid].astype(np.uint8)
                    scale=dict(minimum=low,maximum=high,unit=descriptor['target_unit'],scope='display_sample')
                data=BytesIO();Image.fromarray(rgb).save(data,format='PNG');raw=data.getvalue()
                bundle.writestr(f'image-{image}.png',raw)
                visual=dict(image=image,source_id=state['source_id'],png='data:image/png;base64,'+base64.b64encode(raw).decode(),scale=scale)
                visuals.append(visual)
                record={k:v for k,v in state.items() if k!='owner'}
                record.update(mapped_pixels=mapped,unmapped_pixels=int(array.size)-mapped,
                    unmapped_meaning='not_requested_or_cleared_geometry_not_unknown_material')
                image_records.append(record)
                if state['geometry'] is not None:bundle.writestr(f'image-{image}.regions.json',json_bytes(state['geometry']))
        record=dict(protocol='saved-model-prediction/1',id=context['task_id'],project_id=context['intent']['caller']['project_id'],
            session_id=context['intent']['caller']['session_id'],intent_sha256=context['intent_sha256'],model=descriptor,
            input=source,parameters=params,task=descriptor['task'],observations=count,excluded_observations=0,
            exclusion_policy='reject_nonfinite_no_imputation_no_row_deletion',truth_provided=False,metrics=None,
            score_definition=descriptor['score_definition'],score_note=descriptor['score_note'],
            score_columns=[dict(column='score_'+str(i),class_code=c) for i,c in enumerate(classes or [])],
            display_mapping=[dict(image_value=i,class_code=c,name=descriptor['class_names'].get(c,c),color=[(53+i*83)%210,(91+i*137)%210,(173+i*59)%210]) for i,c in enumerate(classes or [])],
            images=image_records,visuals=visuals,preview=preview,processing_order=['raw_read_or_declared_csv','spatial_features','upstream_csv_once','selected_search_once','frozen_training_transform','saved_estimator'],
            fit_performed=False,search_performed=False,split_performed=False)
        return record
    finally:
        for array in maps.values():array._mmap.close()
        for state in images:
            if state['owner'] is not None:state['owner']._mmap.close()
